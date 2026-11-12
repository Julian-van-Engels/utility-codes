import argparse
import contextlib
import io
from decimal import Decimal
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import screenshot_to_bill as bill


def transaction(time="2026-10-18 20:44:40", amount="0.09", balance="198.13", location="国铁科林BOT"):
    row = bill.build_record({"location": location, "amount": amount, "time": time})
    return bill.Transaction(row, Decimal(balance) if balance is not None else None, "test.jpg")


class ParsingTests(unittest.TestCase):
    def test_new_locations_and_meal_boundaries(self):
        for location in ("丁香园", "荷园", "寓园", "清青快餐"):
            self.assertEqual(bill.CONFIG["location_category"][location], "食堂")
        for time, tag in (("04:59:59", ""), ("05:00:00", "早餐"), ("10:00:00", "午餐"),
                          ("15:00:00", "晚餐"), ("23:00:00", "")):
            row = transaction(time="2026-10-18 " + time, location="丁香园").row
            self.assertEqual(row[8], tag)

    def test_seconds_and_ocr_spacing(self):
        dt = bill.parse_date("2026-10-1820:44:49")
        self.assertEqual((dt.hour, dt.minute, dt.second), (20, 44, 49))
        self.assertEqual(bill.format_date("２０２６／１０／１８ ２０：４４：４９"), "2026-10-18 20:44:49")
        self.assertEqual(bill.format_date("2026-10-18 20:44"), "2026-10-18 20:44")

    def test_invalid_time_never_falls_back_to_midnight(self):
        for text in ("2026-02-30 12:00:00", "2026-10-18 25:00:00", "2026-10-18 20:44:99", "20:26-10-18 20:44:49"):
            self.assertIsNone(bill.parse_date(text), text)

    def test_money_preserves_sign_and_rejects_garbage(self):
        self.assertEqual(bill.format_money("￥1,234.50"), "1234.50")
        self.assertEqual(bill.format_money("-1.20"), "-1.20")
        for value in ("abc12.3", "1.2.3", "1,23.50", "NaN", "1e3"):
            self.assertEqual(bill.format_money(value), "")
        self.assertIsNone(bill.build_record({"location": "荷园", "amount": "-1.20", "time": "2026-10-18 12:00:00"}))

    def test_transfer_and_date_without_time(self):
        row = transaction(location="在线充值", amount="200.00").row
        self.assertEqual(row[1:3], ["转账", ""])
        self.assertEqual(row[4:6], ["中国银行一类", "校园卡"])
        row = transaction(time="2026-10-18", location="荷园").row
        self.assertEqual(row[0], "2026-10-18")
        self.assertEqual(row[8], "")

    def test_row_clustering_uses_scale_not_total_height(self):
        blocks = [(100, 10, "荷园"), (101, 35, "12.00"), (130, 10, "荷园"), (131, 35, "15.00")]
        self.assertEqual(len(bill.cluster_rows(blocks, 20000, width=250)), 2)


class ReconciliationTests(unittest.TestCase):
    def test_same_minute_real_transactions_both_survive(self):
        first, second = transaction(), transaction(time="2026-10-18 20:44:49", balance="198.04")
        rows, warnings = bill.deduplicate([first, second, first])
        self.assertEqual(len(rows), 2)
        self.assertTrue(any("分别保留" in w for w in warnings))

    def test_same_second_different_balance_is_not_deleted(self):
        rows, warnings = bill.deduplicate([transaction(), transaction(balance="198.04")])
        self.assertEqual(len(rows), 2)
        self.assertTrue(warnings)

    def test_missing_balance_does_not_silently_delete(self):
        rows, warnings = bill.deduplicate([transaction(balance=None), transaction(balance=None)])
        self.assertEqual(len(rows), 2)
        self.assertTrue(any("缺少余额" in w for w in warnings))

    def test_balance_mismatch_and_recharge(self):
        newer = transaction(balance="198.04", time="2026-10-18 20:44:49")
        self.assertEqual(bill.validate_balances([newer, transaction()]), [])
        self.assertTrue(bill.validate_balances([transaction(balance="190"), transaction()]))
        recharge = transaction(time="2026-10-19 12:00:00", amount="200", balance="398.13", location="在线充值")
        self.assertEqual(bill.validate_balances([recharge, transaction()]), [])
        self.assertEqual(bill.validate_boundaries([[transaction()], [newer]]), [])

    def test_preserves_all_manually_edited_fields(self):
        old = transaction().row.copy()
        old[2], old[4], old[8] = "自定义分类", "自定义账户", "#恋爱"
        rows, warnings = bill.merge_existing([old], [transaction()])
        self.assertEqual(rows, [old])
        self.assertEqual(warnings, [])

    def test_ambiguous_old_minute_record_is_not_overwritten(self):
        old = transaction().row.copy()
        old[0], old[8] = "2026-10-18 20:44", "#保留"
        rows, warnings = bill.merge_existing([old], [transaction(), transaction(time="2026-10-18 20:44:49", balance="198.04")])
        self.assertEqual(rows, [old])
        self.assertEqual(len(warnings), 1)
        self.assertIn("未追加该组", warnings[0])

    def test_old_minute_record_matches_single_candidate(self):
        old = transaction().row.copy()
        old[0], old[8] = "2026-10-18 20:44", "#保留"
        rows, warnings = bill.merge_existing([old], [transaction()])
        self.assertEqual(rows, [old])
        self.assertEqual(warnings, [])


class FileAndOcrTests(unittest.TestCase):
    def test_cli_append_preserves_labels_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as folder:
            output, image = Path(folder) / "bills.csv", Path(folder) / "screenshot.jpg"
            image.touch()
            old = transaction().row.copy()
            old[8] = "#人工标签"
            bill.write_csv(output, [old])
            recognized = [transaction(), transaction(time="2026-10-19 12:00:00")]
            args = ["screenshot_to_bill.py", "--out", str(output), str(image)]
            with patch("sys.argv", args), patch.object(bill, "image_transactions", return_value=(recognized, [])), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(bill.main(), 0)
                result = bill.read_existing(output)
                self.assertEqual(len(result), 2)
                self.assertEqual(result[0], old)
                saved = output.read_bytes()
                backups = list(Path(folder).glob("*.bak.*"))
                self.assertEqual(len(backups), 1)
                self.assertEqual(bill.main(), 0)
                self.assertEqual(output.read_bytes(), saved)
                self.assertEqual(list(Path(folder).glob("*.bak.*")), backups)

    def test_report_cannot_overwrite_input_image(self):
        with tempfile.TemporaryDirectory() as folder:
            image = Path(folder) / "source.jpg"
            image.write_bytes(b"original")
            args = ["screenshot_to_bill.py", "--out", str(Path(folder) / "out.csv"), "--report", str(image), str(image)]
            with patch("sys.argv", args), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                bill.main()
            self.assertEqual(image.read_bytes(), b"original")

    def test_atomic_backup_and_idempotency(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "bills.csv"
            old = transaction().row
            self.assertIsNone(bill.write_csv(path, [old]))
            self.assertIsNone(bill.write_csv(path, [old]))
            original = path.read_bytes()
            extra = transaction(time="2026-10-19 12:00:00").row
            backup = bill.write_csv(path, [old, extra])
            self.assertEqual(backup.read_bytes(), original)
            self.assertEqual(bill.read_existing(path), [old, extra])

    def test_bad_existing_file_is_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "bad.csv"
            path.write_text("wrong,header\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                bill.read_existing(path)

    def test_image_paths_are_case_insensitive_sorted_and_unique(self):
        with tempfile.TemporaryDirectory() as folder:
            first, second = Path(folder) / "A.JPG", Path(folder) / "B.png"
            first.touch(); second.touch()
            args = argparse.Namespace(dir=folder, images=[str(first)])
            self.assertEqual(bill.collect_images(args), [str(first.resolve()), str(second.resolve())])

    def test_empty_ocr_is_safe(self):
        from PIL import Image
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "blank.png"
            Image.new("RGB", (1080, 2600), "white").save(path)
            with patch.object(bill, "get_ocr_engine", return_value=lambda tile: (None, None)):
                self.assertEqual(bill.ocr_image(path), [])

    def test_tile_overlap_keeps_each_text_block_once(self):
        from PIL import Image
        # 核心区边界 1200，两侧分段都能看到同一条文字，但只保留一份。
        result1 = [([[10, 1190], [30, 1190], [30, 1210], [10, 1210]], "边界文字", 1)]
        result2 = [([[10, 70], [30, 70], [30, 90], [10, 90]], "边界文字", 1)]
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "long.png"
            Image.new("RGB", (1080, 2400), "white").save(path)
            with patch.object(bill, "get_ocr_engine", return_value=unittest.mock.Mock(side_effect=[(result1, None), (result2, None)])):
                self.assertEqual(bill.ocr_image(path), [(1200.0, 20.0, "边界文字")])

    def test_partial_data_row_is_reported(self):
        from PIL import Image
        blocks = [(100, 30, "交易地点"), (100, 600, "交易时间"), (200, 30, "荷园"), (200, 350, "12.00")]
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "partial.png"
            Image.new("RGB", (1080, 300), "white").save(path)
            with patch.object(bill, "ocr_image", return_value=blocks):
                rows, warnings = bill.image_transactions(path)
                self.assertEqual(rows, [])
                self.assertTrue(any("无法解析该行" in w for w in warnings))


if __name__ == "__main__":
    unittest.main()
