import gzip
import io
import json
import sys
import unittest
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch
from urllib.error import URLError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import daily_cost as cost

ACCOUNT = "123456789012"
NOW = datetime(2026, 11, 19, 0, tzinfo=cost.UTC)


def row(start="2026-11-18T15:00:00Z", end="2026-11-18T16:00:00Z", amount="1.25", **extra):
    result = dict(bill_billing_period_start_date="2026-11-01T00:00:00Z",
                  line_item_usage_account_id=ACCOUNT, line_item_currency_code="USD",
                  line_item_line_item_type="Usage", line_item_usage_start_date=start,
                  line_item_usage_end_date=end, line_item_unblended_cost=amount,
                  line_item_net_unblended_cost="", line_item_product_code="AmazonEC2")
    result.update(extra)
    return result


class CostTests(unittest.TestCase):
    def test_ec2_product_splits_compute_nat_ebs_and_transfer(self):
        cases = [("USE2-BoxUsage:g4dn.xlarge", "EC2 인스턴스 (g4dn.xlarge)"),
                 ("USE2-SpotUsage:g4dn.xlarge", "EC2 Spot 인스턴스 (g4dn.xlarge)"),
                 ("USE2-NatGateway-Hours", "NAT Gateway 시간 요금"),
                 ("USE2-NatGateway-Bytes", "NAT Gateway 데이터 처리"),
                 ("USE2-EBS:VolumeUsage.gp3", "EBS 볼륨"),
                 ("USE2-EBS:SnapshotUsage", "EBS 스냅샷"),
                 ("USE2-DataTransfer-Regional-Bytes", "데이터 전송 (AmazonEC2 / USE2-DataTransfer-Regional-Bytes)")]
        rows = [row("2026-11-18T00:00:00Z", "2026-11-18T01:00:00Z", "1",
                    line_item_usage_type=usage) for usage, _ in cases]
        result = cost.aggregate(rows, ACCOUNT, NOW)
        details = result["days"]["2026-11-18"]["services"]
        self.assertEqual(dict(details), {label: Decimal("1") for _, label in cases})
        self.assertEqual(sum(details.values()), result["days"]["2026-11-18"]["cost"])
        text = cost.render(result, [], [], NOW)
        # 집계에는 모든 유형을 보존하고 Slack 표시만 기타로 합친다.
        self.assertIn("기타 (3개 항목)", text)
        self.assertIn("$7.00", text)

    def test_vpc_splits_vpn_and_ip_and_preserves_unknown_usage(self):
        for usage, expected in [("USE2-VPN-Usage-Hours:ipsec.1", "Site-to-Site VPN 시간 요금"),
                                ("USE2-PublicIPv4:InUseAddress", "공인 IPv4 사용 중"),
                                ("USE2-PublicIPv4:IdleAddress", "공인 IPv4 미사용"),
                                ("USE2-NewFee", "AmazonVPC / USE2-NewFee")]:
            with self.subTest(usage=usage):
                label = cost.usage_category(row(line_item_product_code="AmazonVPC", line_item_usage_type=usage))
                self.assertEqual(label, expected)

    def test_legacy_report_does_not_guess_instance_cost(self):
        self.assertEqual(cost.usage_category(row()), "AmazonEC2 (세부 사용 유형 수신 대기)")

    def test_small_nonzero_cost_is_not_displayed_as_zero(self):
        result = cost.aggregate([row("2026-11-18T00:00:00Z", "2026-11-18T01:00:00Z", "0.0001",
                                     line_item_usage_type="USE2-NatGateway-Bytes")], ACCOUNT, NOW)
        text = cost.render(result, [], [], NOW)
        self.assertIn("NAT Gateway 데이터 처리", text)
        self.assertIn("$0.01 미만", text)

    def test_summary_preserves_all_costs_with_at_most_five_rows(self):
        services = {f"항목 {i}": Decimal(i) / 100 for i in range(1, 31)}
        services["0원"] = Decimal("0")
        summary = cost.cost_summary(services)
        self.assertEqual(len(summary), 5)
        self.assertEqual([value for _, value in summary[:4]],
                         [Decimal(".30"), Decimal(".29"), Decimal(".28"), Decimal(".27")])
        self.assertEqual(summary[-1][0], "기타 (26개 항목)")
        self.assertEqual(sum(value for _, value in summary), sum(services.values()))

    def test_summary_five_items_are_not_unnecessarily_grouped(self):
        services = {f"항목 {i}": Decimal(i) for i in range(1, 6)}
        summary = cost.cost_summary(services)
        self.assertEqual(len(summary), 5)
        self.assertFalse(any(name.startswith("기타") for name, _ in summary))
        self.assertEqual(cost.cost_summary({"0원": Decimal("0")}), [])

    def test_table_aligns_korean_and_keeps_signed_other_cost(self):
        services = {"GPU": Decimal("10"), "가": Decimal("9"), "나": Decimal("8"),
                    "다": Decimal("7"), "음수1": Decimal("-.002"), "음수2": Decimal("-.003")}
        summary = cost.cost_summary(services)
        self.assertEqual(summary[-1][1], Decimal("-.005"))
        table = cost.cost_table(services)
        lines = [line for line in table.splitlines() if " | " in line]
        self.assertEqual(len({cost.display_width(line.split(" | ")[0]) for line in lines}), 1)
        self.assertIn("-$0.01 미만", table)

    def test_korean_midnight_boundaries(self):
        rows = [row("2026-11-17T15:00:00Z", "2026-11-17T16:00:00Z", "2"),
                row("2026-11-18T14:00:00Z", "2026-11-18T15:00:00Z", "3"), row()]
        result = cost.aggregate(rows, ACCOUNT, NOW)
        self.assertEqual(result["days"]["2026-11-18"]["cost"], Decimal("5"))
        self.assertEqual(result["days"]["2026-11-18"]["rows"], 2)

    def test_other_accounts_excluded_even_if_export_is_misconfigured(self):
        result = cost.aggregate([row(line_item_usage_account_id="999999999999")], ACCOUNT, NOW)
        self.assertEqual(result["monthly"]["rows"], 0)

    def test_credit_refund_and_monthly_fee_not_allocated_to_one_day(self):
        rows = [row("2026-11-18T00:00:00Z", "2026-11-18T01:00:00Z", "4"),
                row(amount="-2", line_item_line_item_type="Credit"),
                row(amount="-1", line_item_line_item_type="Refund"),
                row("2026-11-01T00:00:00Z", "2026-12-01T00:00:00Z", "6", line_item_line_item_type="Fee")]
        result = cost.aggregate(rows, ACCOUNT, NOW)
        self.assertEqual(result["monthly"]["before"], Decimal("10"))
        self.assertEqual(result["monthly"]["after"], Decimal("7"))
        self.assertEqual(result["days"]["2026-11-18"]["cost"], Decimal("4"))
        self.assertEqual(result["unallocated"], 1)

    def test_net_discount_and_decimal_precision(self):
        result = cost.aggregate([row(line_item_net_unblended_cost="0.1"),
                                 row(line_item_net_unblended_cost="0.2")], ACCOUNT, NOW)
        self.assertEqual(result["monthly"]["before"], Decimal("0.3"))

    def test_month_boundary_reads_both_utc_partitions(self):
        now = datetime(2026, 12, 2, 0, tzinfo=cost.UTC)
        self.assertEqual(cost.required_months(now), ["2026-11", "2026-12"])

    def test_missing_data_is_not_announced_as_zero_spend(self):
        result = cost.aggregate([], ACCOUNT, NOW)
        text = cost.render(result, [], ["2026-11"], NOW)
        self.assertIn("0달러 확정 아님", text)
        self.assertNotIn("전날): $0.00", text)
        self.assertIn("보고서 미수신", text)

    def test_future_day_is_excluded_but_kept_in_billing_month(self):
        result = cost.aggregate([row()], ACCOUNT, NOW)
        self.assertEqual(result["days"]["2026-11-18"]["rows"], 0)
        self.assertEqual(result["monthly"]["before"], Decimal("1.25"))

    def test_manifest_deduplicates_and_rejects_other_buckets(self):
        path = "cur/export/data/BILLING_PERIOD=2026-11/run/part.csv.gz"
        self.assertEqual(cost.manifest_files({"files": [path, path]}, "bucket", "cur/export"), [path])
        with self.assertRaises(ValueError):
            cost.manifest_files({"files": ["s3://other/" + path]}, "bucket", "cur/export")
        with self.assertRaises(ValueError):
            cost.manifest_files({"files": ["cur/other/data/part.csv.gz"]}, "bucket", "cur/export")

    def test_streaming_csv_closes_body(self):
        fields = list(row())
        csv_text = ",".join(fields) + "\n" + ",".join(row()[key] for key in fields) + "\n"
        body = io.BytesIO(gzip.compress(csv_text.encode()))

        class S3:
            def get_object(self, **kwargs):
                return {"ContentLength": len(body.getvalue()), "Body": body}

        self.assertEqual(len(list(cost.iter_csv_rows(S3(), "bucket", ["key"]))), 1)
        self.assertTrue(body.closed)

    def test_stale_report_is_visible(self):
        text = cost.render(cost.aggregate([], ACCOUNT, NOW),
                           [{"month": "2026-11", "updated": NOW - timedelta(hours=40)}], [], NOW)
        self.assertIn("36시간 이상", text)

    def test_slack_network_error_does_not_reveal_url(self):
        secret = "https://hooks.slack.com/services/test/secret/value"
        with patch.object(cost.urllib.request, "urlopen", side_effect=URLError(secret)):
            with self.assertRaises(RuntimeError) as raised:
                cost.post_slack(secret, "test")
        self.assertNotIn(secret, str(raised.exception))
        self.assertTrue(raised.exception.__suppress_context__)

    def test_invalid_currency_and_nonfinite_cost_fail_closed(self):
        for invalid in [row(line_item_currency_code="KRW"), row(amount="NaN")]:
            with self.assertRaises(ValueError):
                cost.aggregate([invalid], ACCOUNT, NOW)


if __name__ == "__main__":
    unittest.main()
