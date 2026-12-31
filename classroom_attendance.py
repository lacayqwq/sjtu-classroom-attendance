#!/usr/bin/env python3
"""SJTU classroom attendance client and command line interface.

Only a verified change in the official attendance records counts as success.
Credentials are read from the macOS keychain or mode-600 credential files.
"""
from __future__ import annotations

import argparse
import base64
import getpass
import json
import os
from pathlib import Path
import queue
import re
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from urllib.parse import parse_qs, quote, unquote, urlparse

from attendance_state import now_iso, record_operation

import requests
from bs4 import BeautifulSoup

HOST = "mlearning.sjtu.edu.cn"
ORIGIN = f"https://{HOST}"
SSO_HOST = "jaccount.sjtu.edu.cn"
KEYCHAIN_SERVICE = "kimi-sjtu-campus"
DEFAULT_TRIGGER = f"{ORIGIN}/lms/mobile2/forscan/?rollCallToken=0&signHistoryId=0"
USER_AGENT = "SJTU-Classroom-Attendance/1.0 (+https://github.com/lacayqwq)"


class AttendanceError(RuntimeError):
    pass


def emit(ok: bool, **fields) -> None:
    print(json.dumps({"ok": ok, **fields}, ensure_ascii=False))


def credential_read(account: str) -> str | None:
    if Path("/usr/bin/security").exists():
        result = subprocess.run(["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-a", account, "-w"], capture_output=True, text=True)
        if result.returncode == 0:
            return result.stdout.strip()
    path = Path.home() / ".config" / "sjtu-campus" / "credentials" / account
    return path.read_text(encoding="utf-8").strip() if path.exists() else None


def credential_write(account: str, value: str) -> None:
    if Path("/usr/bin/security").exists():
        subprocess.run(["security", "add-generic-password", "-s", KEYCHAIN_SERVICE, "-a", account, "-w", value, "-U"], check=True)
        return
    path = Path.home() / ".config" / "sjtu-campus" / "credentials" / account
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value, encoding="utf-8")
    path.chmod(0o600)


def configure() -> None:
    if Path("/usr/bin/osascript").exists():
        def ask(message, secret=False):
            hidden = " with hidden answer" if secret else ""
            result = subprocess.run(["/usr/bin/osascript", "-e", f'display dialog "{message}" default answer ""{hidden} with title "校园助手"'], capture_output=True, text=True)
            if result.returncode:
                raise AttendanceError("用户取消了凭据输入")
            match = re.search(r"text returned:(.*)$", result.stdout.strip())
            return match.group(1) if match else result.stdout.strip()
        username, password = ask("请输入 jAccount 用户名"), ask("请输入 jAccount 密码", True)
    else:
        username, password = input("jAccount 用户名："), getpass.getpass("jAccount 密码：")
    if not username or not password:
        raise AttendanceError("用户名和密码不能为空")
    credential_write("jaccount-username", username)
    credential_write("jaccount-password", password)
    emit(True, configured=True)


def validate_qr(url: str) -> tuple[str, str, str]:
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.hostname != HOST or not parsed.path.startswith("/lms/mobile2/forscan"):
        raise ValueError("不是有效的 mlearning forscan 二维码链接")
    query = parse_qs(parsed.query)
    token, history, course = (query.get(key, [""])[0] for key in ("rollCallToken", "signHistoryId", "courseCode"))
    if not token or not history:
        raise ValueError("二维码缺少 rollCallToken 或 signHistoryId")
    if not course.isdigit():
        raise ValueError("二维码缺少有效的 courseCode")
    return token, history, course


def record_keys(items):
    return {(str(item.get("rollcallNum", "")), str(item.get("state", "")), str(item.get("updatedDate", ""))) for item in items}


def verification(before, after, history):
    old_total, new_total = before.get("total"), after.get("total")
    if isinstance(old_total, int) and isinstance(new_total, int) and new_total > old_total:
        return True, f"考勤记录总数由 {old_total} 增至 {new_total}"
    if record_keys(after["items"]) - record_keys(before["items"]):
        return True, "回读到新的点名记录或状态变化"
    if history and any(history in json.dumps(item, ensure_ascii=False) for item in after["items"]):
        return True, "回读到本次 signHistoryId 对应记录"
    return False, "提交后暂未回读到新增考勤记录"


def verification_result(before, after, history):
    if history and any(history in json.dumps(item, ensure_ascii=False) for item in before["items"]):
        return {"verified": True, "alreadyRecorded": True, "status": "already_recorded", "reason": "本次点名在提交前已有考勤记录"}
    verified, reason = verification(before, after, history)
    if verified:
        return {"verified": True, "alreadyRecorded": False, "status": "confirmed_new", "reason": reason}
    return {"verified": False, "alreadyRecorded": False, "status": "no_new", "reason": "未查到新增考勤记录，需保留为待核实"}


@dataclass
class AttendanceClient:
    session: requests.Session

    @classmethod
    def create(cls):
        session = requests.Session()
        session.trust_env = False
        session.headers.update({"User-Agent": USER_AGENT, "Accept-Language": "zh-CN,zh;q=0.9"})
        return cls(session)

    def token(self) -> str:
        for cookie in self.session.cookies:
            if cookie.name == "token":
                return unquote(cookie.value).strip('"')
        return ""

    def token_valid(self) -> bool:
        token = self.token()
        if not token:
            return False
        try:
            part = token.split(".")[1]
            payload = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
            return time.time() < payload.get("exp", time.time() + 60) - 60
        except Exception:
            return True

    def authenticate(self, trigger=DEFAULT_TRIGGER, attempts=4) -> bool:
        username, password = credential_read("jaccount-username"), credential_read("jaccount-password")
        if not username or not password:
            raise AttendanceError("请先运行 configure 配置 jAccount 凭据")
        self.last_error = "登录尝试未成功"
        for attempt in range(1, attempts + 1):
            landing = self.session.get(trigger, timeout=25)
            if SSO_HOST not in landing.url and self.token_valid():
                return True
            query = parse_qs(urlparse(landing.url).query)
            form = BeautifulSoup(landing.text, "html.parser")
            uuid_match = re.search(r"uuid=([a-zA-Z0-9\-]+)", landing.text)
            if not uuid_match:
                self.last_error = "认证页未提取到 UUID"
                continue
            uuid = uuid_match.group(1)
            lt_node, v_node = form.find("input", {"name": "lt"}), form.find("input", {"name": "v"})
            captcha_response = self.session.get(f"https://{SSO_HOST}/jaccount/captcha?uuid={uuid}", headers={"Referer": landing.url}, timeout=20)
            self.warm_ocr()
            captcha = re.sub(r"[^a-z0-9]", "", self.ocr.classification(captcha_response.content).lower())
            if len(captcha) < 2:
                self.last_error = "验证码识别结果为空"
                continue
            payload = {
                "sid": query.get("sid", [""])[0], "client": query.get("client", [""])[0],
                "returl": query.get("returl", [""])[0], "se": query.get("se", [""])[0],
                "v": v_node.get("value", "") if v_node else "",
                "uuid": uuid, "user": username, "pass": password, "captcha": captcha,
                "lt": lt_node.get("value", "p") if lt_node else "p",
            }
            time.sleep(1.1)
            response = self.session.post(f"https://{SSO_HOST}/jaccount/ulogin", data=payload, headers={
                "Referer": landing.url, "Origin": f"https://{SSO_HOST}", "X-Requested-With": "XMLHttpRequest",
                "Accept": "application/json, text/javascript, */*; q=0.01",
            }, timeout=25)
            try:
                result = response.json()
            except ValueError:
                self.last_error = "登录接口未返回 JSON"
                continue
            if result.get("errno") == 0 or result.get("code") == "SUCCESS":
                callback = result.get("url", "")
                if callback and not callback.startswith("http"):
                    callback = f"https://{SSO_HOST}{callback}"
                if callback:
                    self.session.get(callback, timeout=25)
                if self.token():
                    return True
                self.last_error = "登录回调完成但未获得 token"
                return False
            if result.get("error") == "Wrong captcha" or result.get("code") == "WRONG_CAPTCHA":
                self.last_error = f"验证码识别错误（第 {attempt} 次）"
                continue
            self.last_error = f"登录被拒绝：errno={result.get('errno')} error={result.get('error')} code={result.get('code')}"
            return False
        return False

    def warm_ocr(self):
        if not hasattr(self, "ocr"):
            import ddddocr
            self.ocr = ddddocr.DdddOcr(show_ad=False)
        return self.ocr

    def warm(self):
        """Prepare OCR, login and identity before a QR code appears."""
        started = time.monotonic()
        self.warm_ocr()
        reused_login = self.token_valid()
        if not reused_login and not self.authenticate():
            return {"ok": False, "error": getattr(self, "last_error", "登录预热失败"),
                    "warmMs": round((time.monotonic() - started) * 1000, 1)}
        identity = self.identity()
        return {"ok": True, "reusedLogin": reused_login, "identityId": identity.get("id"),
                "warmMs": round((time.monotonic() - started) * 1000, 1)}

    def get(self, path):
        token = self.token()
        if not token:
            raise AttendanceError("登录态中未找到 token")
        response = self.session.get(f"{ORIGIN}{path}", headers={"Authorization": token, "X-Requested-With": "XMLHttpRequest", "Accept": "application/json"}, timeout=25)
        try:
            result = response.json()
        except ValueError:
            raise AttendanceError(f"接口返回非 JSON（HTTP {response.status_code}）")
        code = str(result.get("resultCode", ""))
        if code in {"10001", "10005"}:
            raise AttendanceError("登录态已失效，请重新登录")
        if response.status_code != 200 or code != "200":
            raise AttendanceError(f"接口拒绝请求：{result.get('resultMessage') or result.get('error') or code or response.status_code}")
        return result

    def identity(self):
        cached = getattr(self, "_identity_cache", None)
        if cached is not None:
            return cached
        body = self.get("/lms-canvas-sjtu/users/self").get("body")
        if not isinstance(body, dict) or not body.get("id"):
            raise AttendanceError("未能核对登录身份")
        self._identity_cache = body
        return body

    def records(self, course):
        body = self.get(f"/lms-lti-rollcall-sjtu/sign/records?courseCode={course}&pageNum=1&pageSize=500").get("body") or {}
        items = body.get("dataList") or [] if isinstance(body, dict) else []
        return {"total": body.get("total") if isinstance(body, dict) else None, "items": items}

    def already_recorded(self, history):
        path = self.state_path()
        if not path.exists():
            return False
        try:
            return history in json.loads(path.read_text()).get("verifiedHistoryIds", [])
        except (ValueError, OSError):
            return False

    def state_path(self):
        return Path(os.environ.get("ATTENDANCE_STATE_FILE", str(Path(__file__).with_name("attendance-state.json"))))

    def save_verified(self, history):
        path = self.state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        data = {"verifiedHistoryIds": []}
        if path.exists():
            try:
                data = json.loads(path.read_text())
            except ValueError:
                pass
        values = set(data.get("verifiedHistoryIds", []))
        values.add(history)
        data["verifiedHistoryIds"] = sorted(values)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2))
        temporary.replace(path)

    @staticmethod
    def _send_notification(command):
        try:
            subprocess.run(command, capture_output=True, text=True, timeout=40)
        except (OSError, subprocess.SubprocessError):
            pass  # Notification latency or failure must never block attendance.

    def _notification_loop(self):
        while True:
            command = self._notification_queue.get()
            try:
                self._send_notification(command)
            finally:
                self._notification_queue.task_done()

    def _queue_notification(self, command):
        if not hasattr(self, "_notification_queue"):
            self._notification_queue = queue.Queue(maxsize=32)
        if not hasattr(self, "_notification_thread"):
            self._notification_thread = threading.Thread(target=self._notification_loop, name="feishu-worker", daemon=True)
            self._notification_thread.start()
        try:
            self._notification_queue.put_nowait(command)
        except queue.Full:
            pass

    def notify_feishu(self, kind, course, history, reason="", wait=True):
        if os.environ.get("ATTENDANCE_FEISHU") != "1":
            return 0
        started = time.monotonic()
        display_course = os.environ.get("ATTENDANCE_COURSE_NAME") or course
        script = Path(__file__).with_name("feishu_notify.py")
        command = [sys.executable, str(script), kind, "--course", display_course, "--history", history, "--reason", reason]
        if not wait:
            self._queue_notification(command)
            return 0
        self._send_notification(command)
        return round((time.monotonic() - started) * 1000, 1)

    def submit(self, url, detected_at=None, detected_monotonic=None, verify=True, context=None):
        submit_clock = time.monotonic()
        token, history, course = validate_qr(url)
        operation_id = (context or {}).get("operationId") or f"att-{uuid.uuid4().hex[:12]}"
        if context is not None:
            context.update({"operationId": operation_id, "submitClock": submit_clock,
                            "courseCode": course, "signHistoryId": history})
        base = {"operationId": operation_id, "courseCode": course, "signHistoryId": history}
        if context and context.get("attempt"):
            base["attempt"] = context["attempt"]
        if detected_at:
            base["qrDetectedAt"] = detected_at
        if self.already_recorded(history):
            result = {**base, "verified": True, "alreadyRecorded": True, "status": "already_recorded",
                      "submissionAccepted": False, "reason": "该次点名此前已回读确认，无需重复提交",
                      "verificationCompletedAt": now_iso(), "metrics": {"responseToDisplayMs": 0, "verificationMs": 0, "finalDisplayMs": 0}}
            record_operation(result)
            return result

        self.notify_feishu("detected", course, history, wait=False)
        if not self.token_valid() and not self.authenticate(url):
            result = {**base, "verified": False, "alreadyRecorded": False, "status": "rejected", "submissionAccepted": False,
                      "reason": "jAccount 登录失败，未提交签到", "detail": getattr(self, "last_error", ""),
                      "verificationCompletedAt": now_iso()}
            self.notify_feishu("failure", course, history, result["detail"])
            record_operation(result)
            return result

        identity = self.identity()
        before = self.records(course)
        if context is not None:
            context.update({"before": before, "identity": identity})
        # A manual scan may already have created this exact roll-call record.
        preexisting = verification_result(before, before, history)
        if preexisting["alreadyRecorded"]:
            self.save_verified(history)
            result = {**base, **preexisting, "submissionAccepted": False, "identityId": identity.get("id"),
                      "beforeTotal": before.get("total"), "verificationCompletedAt": now_iso(),
                      "metrics": {"responseToDisplayMs": 0, "verificationMs": 0, "finalDisplayMs": 0}}
            self.notify_feishu("success", course, history, result["reason"])
            record_operation(result)
            return result

        path = f"/lms-lti-rollcall-sjtu/sign/scan/{quote(token, safe='')}/{quote(history, safe='')}"
        request_clock = time.monotonic()
        request_sent = now_iso()
        response = self.session.get(f"{ORIGIN}{path}", headers={
            "Authorization": self.token(), "X-Requested-With": "XMLHttpRequest",
            "Accept": "application/json, text/javascript, */*; q=0.01", "Referer": f"{ORIGIN}/lms/mobile/",
        }, timeout=25)
        response_clock = time.monotonic()
        if context is not None:
            context["responseClock"] = response_clock
        response_received = now_iso()
        try:
            submission = response.json()
            response_type = "json"
        except ValueError:
            submission = {"resultCode": str(response.status_code)}
            response_type = "invalid_json" if response.status_code == 200 else "http_error"
        accepted = response.status_code == 200 and str(submission.get("resultCode", "")) == "200"
        sub_msg = str(submission.get("resultMessage") or submission.get("message") or "")
        already_signed = any(k in sub_msg for k in ("已签到", "重复签到", "已经签到", "already"))
        common = {
            **base, "identityId": identity.get("id"), "beforeTotal": before.get("total"),
            "submissionAccepted": accepted, "httpStatus": response.status_code,
            "businessCode": str(submission.get("resultCode", "")), "businessMessage": sub_msg,
            "responseType": response_type, "requestSentAt": request_sent, "responseReceivedAt": response_received,
        }
        metrics = {
            "responseToDisplayMs": 0, "verificationMs": 0, "finalDisplayMs": 0,
            "signCallToRequestMs": round((request_clock - submit_clock) * 1000, 1),
            "requestMs": round((response_clock - request_clock) * 1000, 1),
        }
        if detected_monotonic is not None:
            metrics["qrToRequestMs"] = round(max(0, request_clock - detected_monotonic) * 1000, 1)
            metrics["qrToResponseMs"] = round(max(0, response_clock - detected_monotonic) * 1000, 1)
        first_display_at = None

        if already_signed:
            self.save_verified(history)
            outcome = {"verified": True, "alreadyRecorded": True, "status": "already_recorded",
                       "reason": f"服务端确认已签到（{sub_msg}）"}
        elif accepted:
            accepted_reason = f"接口已受理，考勤待核实{('：' + sub_msg) if sub_msg else ''}"
            accepted_event = {**common, "verified": False, "alreadyRecorded": False, "status": "accepted",
                              "reason": accepted_reason, "statusVisibleAt": now_iso()}
            metrics["acceptedLogWriteMs"] = record_operation(accepted_event)
            metrics["responseToStatusMs"] = round((time.monotonic() - response_clock) * 1000, 1)
            metrics["acceptedNotificationMs"] = self.notify_feishu("accepted", course, history, accepted_reason)
            first_display_at = now_iso()
            metrics["responseToDisplayMs"] = round((time.monotonic() - response_clock) * 1000, 1)
            if not verify:
                return {**common, "verified": False, "alreadyRecorded": False, "status": "accepted",
                        "reason": accepted_reason, "firstDisplayAt": first_display_at, "metrics": metrics}

            query_errors = []
            readback_succeeded = False
            outcome = {"verified": False, "alreadyRecorded": False, "status": "no_new",
                       "reason": "未查到新增考勤记录，需保留为待核实"}
            for _ in range(5):
                time.sleep(1.5)
                try:
                    after = self.records(course)
                    readback_succeeded = True
                except (AttendanceError, requests.RequestException) as error:
                    query_errors.append(str(error))
                    continue
                outcome = verification_result(before, after, history)
                if outcome["verified"]:
                    self.save_verified(history)
                    break
            if query_errors and not readback_succeeded:
                outcome = {"verified": False, "alreadyRecorded": False, "status": "query_failed",
                           "reason": "考勤查询失败：" + query_errors[-1]}
            elif not outcome["verified"] and query_errors:
                outcome["queryErrors"] = query_errors
            metrics["verificationMs"] = round((time.monotonic() - response_clock) * 1000, 1)
        else:
            outcome = {"verified": False, "alreadyRecorded": False, "status": "rejected",
                       "reason": f"提交接口未接受本次签到{('：' + sub_msg) if sub_msg else ''}"}

        result = {**common, **outcome, "verificationCompletedAt": now_iso(), "metrics": metrics}
        final_started = time.monotonic()
        notification_kind = "success" if result["verified"] else {"no_new": "no_new", "query_failed": "query_failed"}.get(result["status"], "failure")
        metrics["finalNotificationMs"] = self.notify_feishu(notification_kind, course, history, result["reason"])
        first_display_at = first_display_at or now_iso()
        if not accepted:
            metrics["responseToDisplayMs"] = round((time.monotonic() - response_clock) * 1000, 1)
        metrics["finalDisplayMs"] = round((time.monotonic() - final_started) * 1000, 1)
        result["firstDisplayAt"] = first_display_at
        metrics["logWriteMs"] = record_operation(result)
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("configure")
    sub.add_parser("login")
    records = sub.add_parser("records")
    records.add_argument("--course", required=True)
    sign = sub.add_parser("sign")
    sign.add_argument("--url")
    sign.add_argument("--yes", action="store_true")
    args = parser.parse_args()
    if args.command == "configure":
        configure()
        return
    client = AttendanceClient.create()
    if args.command == "login":
        if not client.authenticate():
            emit(False, error="登录失败", detail=getattr(client, "last_error", ""))
            return
        emit(True, loggedIn=True, identityId=client.identity().get("id"))
        return
    if args.command == "records":
        if not client.authenticate():
            emit(False, error="登录失败", detail=getattr(client, "last_error", ""))
            return
        result = client.records(args.course)
        emit(True, courseCode=args.course, total=result["total"], count=len(result["items"]), recent=result["items"][:5])
        return
    url = args.url
    if not url and not sys.stdin.isatty():
        try:
            url = json.load(sys.stdin).get("url", "")
        except (ValueError, AttributeError):
            url = ""
    if not url:
        raise ValueError("请用 --url 或 stdin 提供二维码链接")
    if not args.yes:
        token, history, course = validate_qr(url)
        emit(True, preview=True, courseCode=course, signHistoryId=history, message="仅预览；加 --yes 才会提交")
        return
    result = client.submit(url)
    emit(result.get("verified", False), **result)


if __name__ == "__main__":
    try:
        main()
    except (OSError, AttendanceError, ValueError, requests.RequestException) as error:
        emit(False, error=str(error))
        sys.exit(1)
