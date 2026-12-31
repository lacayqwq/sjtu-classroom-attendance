import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest import mock
from urllib.parse import parse_qs, urlparse

import requests

from attendance_state import now_iso, record_operation
from attendance_worker import AttendanceWorker


def qr(token, history="history123"):
    return f"https://mlearning.sjtu.edu.cn/lms/mobile2/forscan/?courseCode=95142&rollCallToken={token}&signHistoryId={history}"


def wait_until(predicate, timeout=3):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return False


class FakeClient:
    def __init__(self):
        self.accepted_histories = set()
        self.submit = mock.Mock(side_effect=self._submit)
        self.records = mock.Mock(side_effect=self._records)
        self.notify_feishu = mock.Mock(return_value=0)
        self.save_verified = mock.Mock()

    @staticmethod
    def prepare(context):
        context["before"] = {"total": 0, "items": []}
        context["submitClock"] = time.monotonic()
        context["responseClock"] = time.monotonic()

    def accept(self, url, context):
        history = parse_qs(urlparse(url).query)["signHistoryId"][0]
        context.setdefault("signHistoryId", history)
        context.setdefault("courseCode", "95142")
        self.prepare(context)
        self.accepted_histories.add(history)
        result = {
            "operationId": context["operationId"], "attempt": context.get("attempt", 1),
            "courseCode": context["courseCode"], "signHistoryId": history,
            "verified": False, "alreadyRecorded": False, "status": "accepted",
            "submissionAccepted": True, "reason": "接口已受理，考勤待核实",
            "responseReceivedAt": now_iso(), "firstDisplayAt": now_iso(), "metrics": {},
        }
        record_operation(result)
        return result

    def _submit(self, url, detected_at=None, detected_monotonic=None, verify=False, context=None):
        return self.accept(url, context)

    def _records(self, course):
        return {"total": len(self.accepted_histories),
                "items": [{"signHistoryId": history, "state": "SIGNED"} for history in self.accepted_histories]}


class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        root = Path(self.temporary.name)
        self.journal = root / "operations.jsonl"
        self.environment = mock.patch.dict(os.environ, {
            "ATTENDANCE_STATUS_FILE": str(root / "status.json"),
            "ATTENDANCE_OPERATIONS_FILE": str(self.journal),
            "ATTENDANCE_FEISHU": "0",
        })
        self.environment.start()
        self.workers = []
        self.results = []

    def tearDown(self):
        for worker in self.workers:
            worker.stop()
        self.environment.stop()
        self.temporary.cleanup()

    def worker(self, client, **kwargs):
        worker = AttendanceWorker(client, on_result=self.results.append, **kwargs)
        self.workers.append(worker)
        return worker

    def journal_rows(self):
        return [json.loads(line) for line in self.journal.read_text(encoding="utf-8").splitlines()]

    def test_sixty_refreshes_replace_queued_token_and_submit_once(self):
        client = FakeClient()
        worker = self.worker(client)
        timeline = json.loads(Path(__file__).with_name("test_refresh_timeline.json").read_text(encoding="utf-8"))
        times = timeline["tokenStartSeconds"]
        self.assertEqual(len(times), 60)
        for index, at in enumerate(times):
            worker.submit(qr(f"token-{index}"), detected_at=str(at), detected_monotonic=at)
        self.assertEqual(len(worker.snapshot()), 1)
        worker.start()
        self.assertTrue(wait_until(lambda: len(self.results) == 1))
        self.assertEqual(client.submit.call_count, 1)
        self.assertIn("token-59", client.submit.call_args.args[0])
        self.assertEqual(self.results[0]["status"], "confirmed_new")
        self.assertEqual(sum(thread.name == "attendance-worker" and thread.is_alive() for thread in threading.enumerate()), 1)

    def test_timeout_immediately_retries_with_latest_token(self):
        client = FakeClient()
        started = threading.Event()
        release = threading.Event()
        calls = []

        def submit(url, **kwargs):
            context = kwargs["context"]
            calls.append(time.monotonic())
            if len(calls) == 1:
                client.prepare(context)
                started.set()
                release.wait(1)
                raise requests.ReadTimeout("offline timeout")
            return client.accept(url, context)

        client.submit = mock.Mock(side_effect=submit)
        worker = self.worker(client)
        worker.start()
        worker.submit(qr("old-token"))
        self.assertTrue(started.wait(1))
        worker.submit(qr("new-token"))
        release.set()
        self.assertTrue(wait_until(lambda: len(self.results) == 1))
        self.assertEqual(client.submit.call_count, 2)
        self.assertIn("new-token", client.submit.call_args.args[0])
        self.assertLessEqual(calls[1] - calls[0], 1)
        self.assertEqual(self.results[0]["status"], "confirmed_new")
        self.assertEqual(worker.snapshot()["history123"]["attempts"], 2)
        self.assertIn("timeout", [row["status"] for row in self.journal_rows()])

    def test_second_activity_submits_during_first_readback_window(self):
        client = FakeClient()
        first_read = threading.Event()

        def no_new(_):
            first_read.set()
            return {"total": 0, "items": []}

        client.records = mock.Mock(side_effect=no_new)
        worker = self.worker(client, verify_delays=(5, 5, 5, 5))
        worker.start()
        worker.submit(qr("a", "history-a"))
        self.assertTrue(first_read.wait(1))
        worker.submit(qr("b", "history-b"))
        self.assertTrue(wait_until(lambda: client.submit.call_count == 2))
        self.assertEqual(self.results, [])
        self.assertEqual(worker.snapshot()["history-a"]["phase"], "verifying")

    def test_activity_queue_is_bounded(self):
        client = FakeClient()
        worker = self.worker(client, max_activities=2)
        self.assertEqual(worker.submit(qr("a", "history-a")), "queued")
        self.assertEqual(worker.submit(qr("b", "history-b")), "queued")
        self.assertEqual(worker.submit(qr("c", "history-c")), "queue_full")
        self.assertEqual(len(worker.snapshot()), 2)
        self.assertIsNone(worker._thread)

    def test_timeout_retry_count_is_bounded(self):
        client = FakeClient()
        client.submit = mock.Mock(side_effect=requests.ReadTimeout("offline timeout"))
        worker = self.worker(client, max_attempts=2)
        worker.start()
        worker.submit(qr("token"))
        self.assertTrue(wait_until(lambda: len(self.results) == 1))
        self.assertEqual(client.submit.call_count, 2)
        self.assertEqual(self.results[0]["status"], "timeout")
        self.assertEqual([row["status"] for row in self.journal_rows()], ["timeout", "timeout"])

    def test_readback_timeout_does_not_resubmit(self):
        client = FakeClient()
        client.records = mock.Mock(side_effect=requests.ReadTimeout("readback timeout"))
        worker = self.worker(client, max_verify_attempts=2, verify_delays=(0, 0))
        worker.start()
        worker.submit(qr("token"))
        self.assertTrue(wait_until(lambda: len(self.results) == 1))
        self.assertEqual(self.results[0]["status"], "query_failed")
        self.assertEqual(client.submit.call_count, 1)
        self.assertEqual(client.records.call_count, 2)


if __name__ == "__main__":
    unittest.main()
