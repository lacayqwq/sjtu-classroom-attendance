import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock
from classroom_attendance import validate_qr, verification

BASE = "https://mlearning.sjtu.edu.cn/lms/mobile2/forscan/?courseCode=95142&rollCallToken=token123&signHistoryId=history123&fromType=scanRollCall"
BASE_NO_SLASH = "https://mlearning.sjtu.edu.cn/lms/mobile2/forscan?courseCode=95142&rollCallToken=token123&signHistoryId=history123"

_spec = importlib.util.spec_from_file_location("qr_monitor", Path(__file__).with_name("课堂签到提醒.py"))
qr_monitor = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(qr_monitor)

class AttendanceTests(unittest.TestCase):
    def test_valid_qr(self):
        self.assertEqual(validate_qr(BASE), ("token123", "history123", "95142"))
        self.assertEqual(validate_qr(BASE_NO_SLASH), ("token123", "history123", "95142"))

    def test_monitor_matches_forscan_with_and_without_trailing_slash(self):
        self.assertEqual(qr_monitor._match_forscan(BASE), BASE)
        self.assertEqual(qr_monitor._match_forscan(BASE_NO_SLASH), BASE_NO_SLASH)
        self.assertEqual(qr_monitor._extract_history_id(BASE), "history123")
        self.assertEqual(qr_monitor._match_forscan("https://example.com/lms/mobile2/forscan/?courseCode=1&rollCallToken=a&signHistoryId=b"), "")
        self.assertEqual(qr_monitor._match_forscan("https://mlearning.sjtu.edu.cn/lms/mobile2/forscan/?rollCallToken=a"), "")
        self.assertEqual(qr_monitor._match_forscan(None), "")

    def test_rejects_wrong_host_and_missing_fields(self):
        for url in ["https://example.com/lms/mobile2/forscan/?courseCode=1&rollCallToken=a&signHistoryId=b", "https://mlearning.sjtu.edu.cn/lms/mobile2/forscan/?courseCode=95142"]:
            with self.assertRaises(ValueError):
                validate_qr(url)

    def test_total_increase_is_real_confirmation(self):
        before = {"total": 3, "items": []}
        after = {"total": 4, "items": []}
        self.assertTrue(verification(before, after, "history123")[0])

    def test_new_record_is_confirmation(self):
        before = {"total": 1, "items": [{"rollcallNum": 1, "state": "SIGNED", "updatedDate": "2026-01-01"}]}
        after = {"total": 1, "items": before["items"] + [{"rollcallNum": 2, "state": "SIGNED", "updatedDate": "2026-01-02"}]}
        self.assertTrue(verification(before, after, "history123")[0])

    def test_http_200_alone_is_not_confirmation(self):
        before = after = {"total": 1, "items": [{"rollcallNum": 1, "state": "SIGNED", "updatedDate": "2026-01-01"}]}
        self.assertFalse(verification(before, after, "history123")[0])

    def test_auto_sign_reuses_persistent_client(self):
        client = mock.Mock()
        client.submit.return_value = {"verified": True, "status": "confirmed_new"}
        with mock.patch.object(qr_monitor, "_SIGNER", client):
            first = qr_monitor.auto_sign(BASE, detected_at="detected", detected_monotonic=1.0)
            second = qr_monitor.auto_sign(BASE, detected_at="detected", detected_monotonic=2.0)
        self.assertTrue(first["verified"])
        self.assertTrue(second["verified"])
        self.assertEqual(client.submit.call_count, 2)
        self.assertEqual(client.submit.call_args_list[0].kwargs["detected_monotonic"], 1.0)
        self.assertEqual(client.submit.call_args_list[1].kwargs["detected_monotonic"], 2.0)

    def test_pending_histories_survive_monitor_restart(self):
        operations = [
            {"signHistoryId": "pending", "submissionAccepted": True, "status": "no_new"},
            {"signHistoryId": "accepted", "submissionAccepted": True, "status": "accepted"},
            {"signHistoryId": "query", "submissionAccepted": True, "status": "query_failed"},
            {"signHistoryId": "rejected", "submissionAccepted": False, "status": "rejected"},
            {"signHistoryId": "confirmed", "submissionAccepted": True, "status": "confirmed_new"},
        ]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "status.json"
            path.write_text(json.dumps({"operations": operations}), encoding="utf-8")
            with mock.patch.dict(os.environ, {"ATTENDANCE_STATUS_FILE": str(path)}):
                pending = qr_monitor._load_pending_histories()
        self.assertEqual(pending, {"pending", "accepted", "query"})

if __name__ == "__main__":
    unittest.main()
