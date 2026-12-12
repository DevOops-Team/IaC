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
        self.assertIn("네트워크:", text)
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

    def test_fixed_categories_include_all_network_and_dynamodb_in_other(self):
        services = {"EC2 Spot 인스턴스 (g4dn.xlarge)": Decimal("10"),
                    "EC2 인스턴스 (t3.large)": Decimal("2"), "EKS 클러스터 시간 요금": Decimal("1"),
                    "NAT Gateway 데이터 처리": Decimal(".10"), "NAT Gateway 시간 요금": Decimal(".20"),
                    "Site-to-Site VPN 시간 요금": Decimal(".30"), "공인 IPv4 사용 중": Decimal(".40"),
                    "데이터 전송 (AmazonS3 / USE2-DataTransfer-Out-Bytes)": Decimal(".50"),
                    "DynamoDB 읽기 요청": Decimal(".60"), "DynamoDB 쓰기 요청": Decimal(".20"),
                    "S3 저장 공간": Decimal(".10"), "EBS 볼륨": Decimal(".10")}
        summary = dict(cost.cost_summary(services))
        self.assertEqual(list(summary), ["GPU", "EKS", "CPU", "네트워크", "기타"])
        self.assertEqual(summary, {"GPU": Decimal("10"), "EKS": Decimal("1"), "CPU": Decimal("2"),
                                   "네트워크": Decimal("1.50"), "기타": Decimal("1")})
        self.assertEqual(sum(summary.values()), sum(services.values()))

    def test_rounded_rows_equal_total_including_negative_and_tiny_costs(self):
        for amounts in [(".005", ".005", ".005", ".005", ".005"),
                        ("-.005", "-.005", "-.005", "-.005", "-.005"),
                        (".0001", ".0099", "2", "-.003", "1.125")]:
            services = dict(zip(["EC2 Spot 인스턴스 (g4dn.xlarge)", "EKS 클러스터 시간 요금",
                                 "EC2 인스턴스 (t3.large)", "NAT Gateway 데이터 처리", "DynamoDB 읽기 요청"],
                                map(Decimal, amounts)))
            self.assertEqual(sum(value for _, value in cost.displayed_costs(services)),
                             sum(services.values()).quantize(Decimal(".01")))

    def test_native_table_has_right_aligned_amounts_and_bold_final_total(self):
        table = cost.cost_table({"DynamoDB 읽기 요청": Decimal("1.23")})
        self.assertEqual(table["type"], "table")
        self.assertEqual(table["column_settings"][1]["align"], "right")
        self.assertEqual(len(table["rows"]), 7)
        self.assertEqual(table["rows"][5][0]["text"], "기타")
        final = table["rows"][-1]
        for cell, expected in zip(final, ["합계", "$1.23"]):
            element = cell["elements"][0]["elements"][0]
            self.assertEqual(element["text"], expected)
            self.assertTrue(element["style"]["bold"])

    def test_webhook_posts_real_table_blocks(self):
        blocks = [{"type": "table", "rows": [[{"type": "raw_text", "text": "test"}]]}]
        response = unittest.mock.MagicMock()
        response.__enter__.return_value.status = 200
        response.__enter__.return_value.read.return_value = b"ok"
        with patch.object(cost.urllib.request, "urlopen", return_value=response) as opened:
            cost.post_slack("https://hooks.slack.com/services/test/secret/value", "비용", blocks=blocks)
        import json
        payload = json.loads(opened.call_args.args[0].data)
        self.assertEqual(payload["blocks"], blocks)
        self.assertEqual(payload["text"], "비용")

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
        self.assertIn("집계 대기", text)
        self.assertNotIn("전날): $0.00", text)
        self.assertNotIn("$0.00", text)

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

    def test_message_omits_explanations_monthly_credit_and_update_time(self):
        text = cost.render(cost.aggregate([], ACCOUNT, NOW),
                           [{"month": "2026-11", "updated": NOW - timedelta(hours=40)}], [], NOW)
        for removed in ["36시간", "크레딧", "환불", "보고서", "재집계", "잠정", "갱신"]:
            self.assertNotIn(removed, text)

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
