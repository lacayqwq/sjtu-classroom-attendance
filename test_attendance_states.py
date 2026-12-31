import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest import mock

from attendance_daemon import HeartbeatCoalescer
from attendance_state import read_status, record_operation, update_service
from classroom_attendance import AttendanceClient, AttendanceError, verification_result

BASE = "https://mlearning.sjtu.edu.cn/lms/mobile2/forscan/?courseCode=95142&rollCallToken=token123&signHistoryId=history123&fromType=scanRollCall"


class FakeResponse:
    status_code = 200
    text = ""

    def json(self):
        return {"resultCode": "200", "resultMessage": "NORMAL"}


class TemporaryStateTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        root = Path(self.temporary.name)
        self.status = root / "status.json"
        self.journal = root / "operations.jsonl"
        self.environment = mock.patch.dict(os.environ, {
            "ATTENDANCE_STATUS_FILE": str(self.status),
            "ATTENDANCE_OPERATIONS_FILE": str(self.journal),
            "ATTENDANCE_STATE_FILE": str(root / "attendance-state.json"),
            "ATTENDANCE_FEISHU": "0",
        })
        self.environment.start()

    def tearDown(self):
        self.environment.stop()
        self.temporary.cleanup()

    def client(self, record_results):
        client = AttendanceClient.create()
        client.session.get = mock.Mock(return_value=FakeResponse())
        client.token = mock.Mock(return_value="offline-token")
        client.already_recorded = mock.Mock(return_value=False)
        client.authenticate = mock.Mock(return_value=True)
        client.identity = mock.Mock(return_value={"id": 10001})
        client.records = mock.Mock(side_effect=record_results)
        client.notify_feishu = mock.Mock(return_value=0)
        return client

    def journal_rows(self):
        return [json.loads(line) for line in self.journal.read_text(encoding="utf-8").splitlines()]

    def test_manual_record_already_exists_without_new_total(self):
        record = {"signHistoryId": "history123", "state": "SIGNED"}
        result = verification_result({"total": 1, "items": [record]}, {"total": 1, "items": [record]}, "history123")
        self.assertTrue(result["verified"])
        self.assertTrue(result["alreadyRecorded"])
        self.assertEqual(result["status"], "already_recorded")

    def test_same_total_without_matching_record_stays_pending(self):
        before = after = {"total": 1, "items": [{"rollcallNum": 1, "state": "SIGNED"}]}
        result = verification_result(before, after, "history123")
        self.assertFalse(result["verified"])
        self.assertEqual(result["status"], "no_new")

    def test_existing_official_record_skips_duplicate_submission(self):
        before = {"total": 1, "items": [{"signHistoryId": "history123", "state": "SIGNED"}]}
        client = self.client([before])
        result = client.submit(BASE)
        self.assertEqual(result["status"], "already_recorded")
        self.assertFalse(result["submissionAccepted"])
        client.session.get.assert_not_called()
        self.assertEqual([row["status"] for row in self.journal_rows()], ["already_recorded"])

    def test_accepted_is_visible_before_no_new_result(self):
        before = {"total": 1, "items": [{"rollcallNum": 1, "state": "SIGNED"}]}
        client = self.client([before, before, before, before, before, before])
        with mock.patch("classroom_attendance.time.sleep", return_value=None):
            result = client.submit(BASE)
        self.assertEqual(result["status"], "no_new")
        self.assertFalse(result["verified"])
        self.assertTrue(result["submissionAccepted"])
        rows = self.journal_rows()
        self.assertEqual([row["status"] for row in rows], ["accepted", "no_new"])
        self.assertEqual(len({row["operationId"] for row in rows}), 1)
        self.assertEqual([call.args[0] for call in client.notify_feishu.call_args_list], ["detected", "accepted", "no_new"])
        self.assertGreaterEqual(result["metrics"]["responseToDisplayMs"], 0)
        self.assertGreaterEqual(result["metrics"]["verificationMs"], 0)
        self.assertIn("+08:00", result["responseReceivedAt"])
        current = read_status(self.status)
        self.assertEqual(len(current["operations"]), 1)
        self.assertEqual(current["operations"][0]["status"], "no_new")

    def test_submit_without_verify_returns_accepted_and_context(self):
        before = {"total": 1, "items": [{"rollcallNum": 1, "state": "SIGNED"}]}
        client = self.client([before])
        context = {}
        result = client.submit(BASE, verify=False, context=context)
        self.assertEqual(result["status"], "accepted")
        self.assertFalse(result["verified"])
        self.assertEqual(context["before"], before)
        self.assertEqual(context["operationId"], result["operationId"])
        self.assertIn("responseClock", context)
        client.records.assert_called_once()
        self.assertEqual([row["status"] for row in self.journal_rows()], ["accepted"])

    def test_query_failure_is_distinct_from_no_new(self):
        before = {"total": 0, "items": []}
        client = self.client([before] + [AttendanceError("offline timeout")] * 5)
        with mock.patch("classroom_attendance.time.sleep", return_value=None):
            result = client.submit(BASE)
        self.assertEqual(result["status"], "query_failed")
        self.assertIn("offline timeout", result["reason"])
        self.assertEqual([row["status"] for row in self.journal_rows()], ["accepted", "query_failed"])

    def test_confirmed_new_is_final_and_late_accepted_cannot_replace_it(self):
        operation = {"operationId": "att-offline", "courseCode": "95142", "signHistoryId": "history123"}
        record_operation({**operation, "status": "accepted", "firstDisplayAt": "2026-12-31T08:07:54+08:00"})
        record_operation({**operation, "status": "confirmed_new", "verified": True})
        record_operation({**operation, "status": "accepted", "reason": "late waiting event"})
        update_service(running=True, pollOk=True, activeMonitors=[])
        current = read_status(self.status)
        self.assertEqual(len(current["operations"]), 1)
        self.assertEqual(current["operations"][0]["status"], "confirmed_new")
        self.assertEqual(current["operations"][0]["firstDisplayAt"], "2026-12-31T08:07:54+08:00")
        self.assertTrue(current["service"]["pollOk"])
        self.assertEqual(len(self.journal_rows()), 3)

    def test_replay_has_seven_operations_and_paired_second_round(self):
        for index in range(5):
            record_operation({"operationId": f"old-{index}", "status": "rejected", "reason": "旧记录字段缺失"})
        for index in range(2):
            operation = {"operationId": f"new-{index}", "httpStatus": 200, "businessCode": "200"}
            record_operation({**operation, "status": "accepted"})
            record_operation({**operation, "status": "no_new", "verified": False})
        current = read_status(self.status)
        self.assertEqual(len(current["operations"]), 7)
        self.assertEqual(len(self.journal_rows()), 9)
        self.assertEqual([item["status"] for item in current["operations"][-2:]], ["no_new", "no_new"])
        self.assertEqual(current["operations"][0].get("httpStatus", "未知"), "未知")

    def test_service_heartbeat_does_not_cover_pending_operation(self):
        record_operation({"operationId": "att-pending", "status": "no_new", "verified": False})
        update_service(running=True, pollOk=True, lastError="")
        current = read_status(self.status)
        self.assertTrue(current["service"]["pollOk"])
        self.assertEqual(current["operations"][0]["status"], "no_new")


    def test_warm_login_skips_authentication_and_records_qr_latency(self):
        before = {"total": 1, "items": [{"rollcallNum": 1, "state": "SIGNED"}]}
        client = self.client([before, before, before, before, before, before])
        client.token_valid = mock.Mock(return_value=True)
        detected_clock = time.monotonic() - 0.01
        with mock.patch("classroom_attendance.time.sleep", return_value=None):
            result = client.submit(BASE, detected_at="2026-12-31T08:45:00+08:00", detected_monotonic=detected_clock)
        client.authenticate.assert_not_called()
        self.assertEqual(result["qrDetectedAt"], "2026-12-31T08:45:00+08:00")
        metrics = result["metrics"]
        self.assertGreaterEqual(metrics["qrToRequestMs"], 0)
        self.assertGreaterEqual(metrics["qrToResponseMs"], metrics["qrToRequestMs"])
        self.assertGreaterEqual(metrics["signCallToRequestMs"], 0)
        self.assertGreaterEqual(metrics["requestMs"], 0)
        self.assertIn("requestSentAt", result)
        self.assertFalse(client.notify_feishu.call_args_list[0].kwargs["wait"])

    def test_identity_is_cached_per_client(self):
        client = AttendanceClient.create()
        client.get = mock.Mock(return_value={"body": {"id": 10001, "name": "offline"}})
        first = client.identity()
        second = client.identity()
        self.assertIs(first, second)
        client.get.assert_called_once_with("/lms-canvas-sjtu/users/self")

    def test_warm_reuses_login_and_prepares_ocr(self):
        client = AttendanceClient.create()
        client.warm_ocr = mock.Mock()
        client.token_valid = mock.Mock(return_value=True)
        client.authenticate = mock.Mock(return_value=True)
        client.identity = mock.Mock(return_value={"id": 10001})
        result = client.warm()
        self.assertTrue(result["ok"])
        self.assertTrue(result["reusedLogin"])
        client.warm_ocr.assert_called_once()
        client.authenticate.assert_not_called()

    def test_detected_notification_is_nonblocking(self):
        client = AttendanceClient.create()
        thread = mock.Mock()
        with mock.patch.dict(os.environ, {"ATTENDANCE_FEISHU": "1"}), \
                mock.patch("classroom_attendance.threading.Thread", return_value=thread) as thread_class, \
                mock.patch("classroom_attendance.subprocess.run") as run:
            elapsed = client.notify_feishu("detected", "95142", "history123", wait=False)
        self.assertEqual(elapsed, 0)
        thread_class.assert_called_once()
        thread.start.assert_called_once()
        run.assert_not_called()


class HeartbeatTests(unittest.TestCase):
    def test_heartbeats_are_summarized_with_first_last_and_count(self):
        clock = mock.Mock(return_value=0)
        heartbeat = HeartbeatCoalescer(clock=clock)
        first = heartbeat.add()
        self.assertEqual(first["count"], 1)
        clock.return_value = 10
        self.assertIsNone(heartbeat.add())
        clock.return_value = 60
        summary = heartbeat.add()
        self.assertEqual(summary["count"], 3)
        self.assertEqual(summary["firstAt"], first["firstAt"])
        clock.return_value = 70
        self.assertIsNone(heartbeat.add())
        final = heartbeat.finish()
        self.assertTrue(final["final"])
        self.assertEqual(final["count"], 4)
        self.assertIsNotNone(final["lastAt"])
        self.assertIsNone(heartbeat.finish())


if __name__ == "__main__":
    unittest.main()
