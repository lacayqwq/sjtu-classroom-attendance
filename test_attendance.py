import unittest
from classroom_attendance import validate_qr, verification

BASE = "https://mlearning.sjtu.edu.cn/lms/mobile2/forscan/?courseCode=95142&rollCallToken=token123&signHistoryId=history123&fromType=scanRollCall"

class AttendanceTests(unittest.TestCase):
    def test_valid_qr(self):
        self.assertEqual(validate_qr(BASE), ("token123", "history123", "95142"))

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

if __name__ == "__main__":
    unittest.main()
