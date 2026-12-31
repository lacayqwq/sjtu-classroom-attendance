#!/usr/bin/env python3
"""Bounded, latest-token-first attendance submission and readback scheduler."""
from __future__ import annotations

import threading
import time
import uuid

import requests

from classroom_attendance import AttendanceError, now_iso, record_operation, validate_qr, verification_result


class AttendanceWorker:
    """One worker thread, one bounded activity map, no per-QR threads."""

    def __init__(self, client, on_result=None, max_activities=4, max_attempts=5,
                 max_verify_attempts=5, verify_delays=(0.5, 1, 2, 4), retry_delay=1):
        self.client = client
        self.on_result = on_result
        self.max_activities = max_activities
        self.max_attempts = max_attempts
        self.max_verify_attempts = max_verify_attempts
        self.verify_delays = tuple(verify_delays)
        self.retry_delay = retry_delay
        self._tasks = {}
        self._condition = threading.Condition()
        self._stop = False
        self._thread = None

    def start(self):
        with self._condition:
            if self._thread and self._thread.is_alive():
                return
            self._stop = False
            self._thread = threading.Thread(target=self._run, name="attendance-worker", daemon=True)
            self._thread.start()

    def stop(self, timeout=5):
        with self._condition:
            self._stop = True
            self._condition.notify_all()
        if self._thread:
            self._thread.join(timeout=timeout)

    def wait_idle(self, timeout=15):
        deadline = time.monotonic() + timeout
        with self._condition:
            while any(task["phase"] != "final" for task in self._tasks.values()):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._condition.wait(timeout=remaining)
            return True

    def submit(self, url, detected_at=None, detected_monotonic=None):
        """Queue one activity or replace its not-yet-used token with the latest one."""
        _, history, course = validate_qr(url)
        with self._condition:
            existing = self._tasks.get(history)
            if existing:
                if existing["phase"] in {"queued", "submitting"}:
                    existing.update({"latestUrl": url, "latestDetectedAt": detected_at,
                                     "latestDetectedMonotonic": detected_monotonic, "courseCode": course})
                    self._condition.notify_all()
                return existing.get("finalStatus", existing["phase"])
            active = sum(task["phase"] != "final" for task in self._tasks.values())
            if active >= self.max_activities:
                return "queue_full"
            now = time.monotonic()
            self._tasks[history] = {
                "history": history, "courseCode": course, "latestUrl": url,
                "latestDetectedAt": detected_at, "latestDetectedMonotonic": detected_monotonic,
                "firstDetectedAt": detected_at, "phase": "queued", "attempts": 0,
                "nextAttemptAt": now, "verifyAttempts": 0, "nextVerifyAt": None,
                "queryErrors": [], "readbackSucceeded": False,
            }
            self._condition.notify_all()
            return "queued"

    def snapshot(self):
        with self._condition:
            return {history: {"phase": task["phase"], "attempts": task["attempts"],
                              "verifyAttempts": task["verifyAttempts"],
                              "finalStatus": task.get("finalStatus")}
                    for history, task in self._tasks.items()}

    def _next_locked(self):
        now = time.monotonic()
        for task in self._tasks.values():
            if task["phase"] == "queued" and task["nextAttemptAt"] <= now:
                task["phase"] = "submitting"
                return "submit", task
        for task in self._tasks.values():
            if task["phase"] == "verifying" and task["nextVerifyAt"] <= now:
                task["phase"] = "reading"
                return "verify", task
        return None

    def _wait_locked(self):
        now = time.monotonic()
        due = []
        for task in self._tasks.values():
            if task["phase"] == "queued":
                due.append(task["nextAttemptAt"])
            elif task["phase"] == "verifying":
                due.append(task["nextVerifyAt"])
        self._condition.wait(timeout=max(0.01, min(due) - now) if due else 0.5)

    def _run(self):
        while True:
            with self._condition:
                if self._stop:
                    return
                item = self._next_locked()
                if not item:
                    self._wait_locked()
                    continue
            kind, task = item
            try:
                if kind == "submit":
                    self._run_submission(task)
                else:
                    self._run_verification(task)
            except Exception as error:
                # Keep the fixed worker alive without logging a QR-bearing URL.
                if kind == "submit":
                    self._submission_error(task, error)
                else:
                    self._verification_error(task, error)

    def _verification_error(self, task, error):
        outcome = {"verified": False, "alreadyRecorded": False, "status": "query_failed",
                   "reason": f"回读调度异常：{type(error).__name__}"}
        self._finish_verification(task, outcome)

    def _run_submission(self, task):
        task["attempts"] += 1
        context = {"operationId": f"att-{uuid.uuid4().hex[:12]}", "attempt": task["attempts"]}
        task["context"] = context
        try:
            result = self.client.submit(
                task["latestUrl"], detected_at=task["latestDetectedAt"],
                detected_monotonic=task["latestDetectedMonotonic"], verify=False, context=context,
            )
        except requests.Timeout:
            self._submission_timeout(task)
            return
        except Exception as error:
            self._submission_error(task, error)
            return
        result.setdefault("attempt", task["attempts"])
        if result.get("status") == "accepted":
            with self._condition:
                task["accepted"] = result
                task["phase"] = "verifying"
                task["verifyAttempts"] = 0
                task["nextVerifyAt"] = time.monotonic()  # first readback is immediate
                self._condition.notify_all()
            return
        if result.get("verified") or task["attempts"] >= self.max_attempts:
            self._finish(task, result)
            return
        with self._condition:
            task["phase"] = "queued"
            task["nextAttemptAt"] = time.monotonic() + self.retry_delay
            self._condition.notify_all()

    def _submission_timeout(self, task):
        """The owner explicitly requested immediate retry after a submission timeout."""
        context = task.get("context", {})
        final = task["attempts"] >= self.max_attempts
        result = {
            "operationId": context.get("operationId"), "attempt": task["attempts"],
            "courseCode": task["courseCode"], "signHistoryId": task["history"],
            "verified": False, "alreadyRecorded": False, "status": "timeout",
            "submissionAccepted": False,
            "reason": "提交超时，已达重试上限" if final else "提交超时，立即使用最新 token 重试",
            "verificationCompletedAt": now_iso(),
            "metrics": {"submissionAttemptMs": round((time.monotonic() - context.get("submitClock", time.monotonic())) * 1000, 1)},
        }
        record_operation(result)
        if final:
            self.client.notify_feishu("failure", task["courseCode"], task["history"], result["reason"])
            self._finish(task, result)
            return
        with self._condition:
            task["phase"] = "queued"
            task["nextAttemptAt"] = time.monotonic()  # no sleep; latestUrl may have changed meanwhile
            self._condition.notify_all()

    def _submission_error(self, task, error):
        detail = str(error)[:180] if isinstance(error, AttendanceError) else type(error).__name__
        result = {
            "operationId": task.get("context", {}).get("operationId"),
            "attempt": task["attempts"], "courseCode": task["courseCode"],
            "signHistoryId": task["history"], "verified": False, "alreadyRecorded": False,
            "status": "rejected", "submissionAccepted": False,
            "reason": f"提交执行异常：{detail}", "verificationCompletedAt": now_iso(),
        }
        if task["attempts"] >= self.max_attempts:
            record_operation(result)
            self.client.notify_feishu("failure", task["courseCode"], task["history"], result["reason"])
            self._finish(task, result)
            return
        record_operation(result)
        with self._condition:
            task["phase"] = "queued"
            task["nextAttemptAt"] = time.monotonic() + self.retry_delay
            self._condition.notify_all()

    def _defer_readback(self, task):
        index = min(task["verifyAttempts"] - 1, len(self.verify_delays) - 1)
        with self._condition:
            task["phase"] = "verifying"
            task["nextVerifyAt"] = time.monotonic() + self.verify_delays[index]
            self._condition.notify_all()

    def _run_verification(self, task):
        task["verifyAttempts"] += 1
        history = task["history"]
        try:
            after = self.client.records(task["courseCode"])
            task["readbackSucceeded"] = True
            outcome = verification_result(task["context"]["before"], after, history)
        except (AttendanceError, requests.RequestException) as error:
            task["queryErrors"].append(str(error)[:180])
            if task["verifyAttempts"] >= self.max_verify_attempts:
                outcome = {"verified": False, "alreadyRecorded": False, "status": "query_failed",
                           "reason": "考勤查询失败：" + task["queryErrors"][-1]}
            else:
                self._defer_readback(task)
                return
        except Exception as error:
            task["queryErrors"].append(type(error).__name__)
            if task["verifyAttempts"] >= self.max_verify_attempts:
                outcome = {"verified": False, "alreadyRecorded": False, "status": "query_failed",
                           "reason": "考勤查询失败：" + type(error).__name__}
            else:
                self._defer_readback(task)
                return
        else:
            if not outcome["verified"] and task["verifyAttempts"] < self.max_verify_attempts:
                self._defer_readback(task)
                return
        if outcome["verified"]:
            self.client.save_verified(history)
        elif task["queryErrors"] and outcome["status"] == "no_new":
            outcome["queryErrors"] = task["queryErrors"]
        self._finish_verification(task, outcome)

    def _finish_verification(self, task, outcome):
        accepted = task["accepted"]
        result = {**accepted, **outcome, "verifyAttempts": task["verifyAttempts"],
                  "verificationCompletedAt": now_iso()}
        metrics = dict(result.get("metrics") or {})
        response_clock = task["context"].get("responseClock", time.monotonic())
        metrics["verificationMs"] = round((time.monotonic() - response_clock) * 1000, 1)
        final_started = time.monotonic()
        kind = "success" if result["verified"] else {"no_new": "no_new", "query_failed": "query_failed"}.get(result["status"], "failure")
        metrics["finalNotificationMs"] = self.client.notify_feishu(kind, task["courseCode"], task["history"], result["reason"])
        metrics["finalDisplayMs"] = round((time.monotonic() - final_started) * 1000, 1)
        result["metrics"] = metrics
        metrics["logWriteMs"] = record_operation(result)
        self._finish(task, result)

    def _finish(self, task, result):
        with self._condition:
            task["phase"] = "final"
            task["finalStatus"] = result.get("status", "unknown")
            task["finalResult"] = result
            self._condition.notify_all()
        if self.on_result:
            try:
                self.on_result(result)
            except Exception:
                pass
