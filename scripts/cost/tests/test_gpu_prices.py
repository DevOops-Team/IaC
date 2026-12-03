import json
import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import gpu_prices as prices

NOW = datetime(2026, 12, 3, tzinfo=timezone.utc)
COUNTS = {"us-east-2a": 5, "us-east-2b": 5, "us-east-2c": 5}


class Client:
    def __init__(self, pages):
        self.pages, self.calls = pages, []

    def get_paginator(self, name):
        self.calls.append(name)
        return self

    def paginate(self, **kwargs):
        self.calls.append(kwargs)
        return self.pages


def spot(zone, value="0.30", when=NOW):
    return {"AvailabilityZone": zone, "InstanceType": "g4dn.xlarge", "ProductDescription": "Linux/UNIX",
            "Timestamp": when, "SpotPrice": value}


def product(value="0.50"):
    return json.dumps({"terms": {"OnDemand": {"term": {"effectiveDate": "2026-01-01T00:00:00Z",
        "priceDimensions": {"hour": {"unit": "Hrs", "beginRange": "0", "endRange": "Inf", "pricePerUnit": {"USD": value}}}}}}})


class GpuPricesTests(unittest.TestCase):
    def current(self, value):
        return {z: {"price": Decimal(value), "effective": NOW} for z in COUNTS}

    def test_derived_threshold_and_boundary_for_all_fifteen(self):
        for value, mode in (("0.35", "SPOT"), ("0.350001", "ON_DEMAND"), ("0.60", "ON_DEMAND")):
            result = prices.compare(Decimal("0.5"), self.current(value), COUNTS, 3, 1, 5)
            self.assertEqual(result["threshold"], Decimal("0.30"))
            self.assertEqual(result["break_even"], Decimal("0.25"))
            self.assertEqual(result["ondemand_hourly"], Decimal("7.5"))
            self.assertEqual(result["recommendation"], mode)

    def test_weighted_total_not_cheapest_zone_or_unweighted_average(self):
        spot = self.current("0.20")
        spot["us-east-2c"]["price"] = Decimal("0.60")
        result = prices.compare(Decimal("0.50"), spot, COUNTS, 3, 1, 5)
        self.assertEqual(result["spot_hourly"], Decimal("5.00"))
        self.assertEqual(result["recommendation"], "SPOT")
        result = prices.compare(Decimal("0.50"), spot, {**COUNTS, "us-east-2c": 10}, 3, 1, 5)
        self.assertEqual(result["spot_hourly"], Decimal("8.00"))
        self.assertEqual(result["recommendation"], "ON_DEMAND")

    def test_spot_pagination_latest_as_of_now_and_unchanged_old_price(self):
        old = NOW - timedelta(days=80)
        rows = [spot(z, "0.4", old) for z in COUNTS]
        c = Client([{"SpotPriceHistory": rows}, {"SpotPriceHistory": [spot("us-east-2a", "0.3"), spot("us-east-2a", "0.1", NOW + timedelta(hours=1))]}])
        result = prices.spot_prices(c, "g4dn.xlarge", COUNTS, NOW)
        self.assertEqual(result["us-east-2a"]["price"], Decimal("0.3"))
        self.assertEqual(result["us-east-2b"]["effective"], old)
        self.assertEqual(c.calls[1]["StartTime"], NOW)
        self.assertEqual(c.calls[1]["EndTime"], NOW)

    def test_missing_az_zero_price_and_conflicting_prices_fail_closed(self):
        for rows in ([spot("us-east-2a")], [spot(z, "0") for z in COUNTS],
                     [spot(z) for z in COUNTS] + [spot("us-east-2a", "0.4")]):
            with self.assertRaises(prices.PriceUnavailable):
                prices.spot_prices(Client([{"SpotPriceHistory": rows}]), "g4dn.xlarge", COUNTS, NOW)

    def test_on_demand_pagination_and_ambiguous_missing_price(self):
        c = Client([{"PriceList": []}, {"PriceList": [product()]}])
        self.assertEqual(prices.ondemand_price(c, "us-east-2", "g4dn.xlarge", NOW), Decimal("0.5"))
        filters = {x["Field"]: x["Value"] for x in c.calls[1]["Filters"]}
        self.assertEqual(filters["regionCode"], "us-east-2")
        self.assertEqual(filters["operatingSystem"], "Linux")
        self.assertEqual(filters["tenancy"], "Shared")
        for rows in ([], [product("0")], [product(), product("0.6")]):
            with self.assertRaises(prices.PriceUnavailable):
                prices.ondemand_price(Client([{"PriceList": rows}]), "us-east-2", "g4dn.xlarge", NOW)

    def test_render_discloses_assumptions_and_instance_only_scope(self):
        spot = self.current("0.30")
        result = prices.compare(Decimal("0.5"), spot, COUNTS, 3, 1, 5)
        text = prices.render(Decimal("0.5"), spot, COUNTS, result, NOW, "g4dn.xlarge", "us-east-2")
        for phrase in ("전체 15대", "Spot $13.50", "온디맨드 $22.50", "추가 손실 1h", "25.0%", "30.0%", "실측 통계가 아닙니다", "자동 배포·교체하지 않습니다"):
            self.assertIn(phrase, text)

    def test_dry_run_failure_never_reads_webhook_or_sends_or_recommends(self):
        env = {"PRICE_REGION": "us-east-2", "INSTANCE_TYPE": "g4dn.xlarge", "AZ_NODE_COUNTS": json.dumps(COUNTS)}
        with patch.dict(os.environ, env), patch.object(prices.boto3, "client") as client, \
             patch.object(prices, "ondemand_price", side_effect=prices.PriceUnavailable("private error")), \
             patch.object(prices, "post_slack") as send:
            result = prices.handler({"dry_run": True}, None)
            self.assertIsNone(result["recommendation"])
            self.assertNotIn("private error", result["text"])
            self.assertFalse(result["sent"])
            self.assertFalse(send.called)
            self.assertNotIn("ssm", [x.args[0] for x in client.call_args_list])

    def test_scheduled_success_sends_using_ssm_without_secret_in_result(self):
        env = {"PRICE_REGION": "us-east-2", "INSTANCE_TYPE": "g4dn.xlarge", "AZ_NODE_COUNTS": json.dumps(COUNTS),
               "TEST_HOURS": "3", "EXTRA_HOURS": "1", "MARGIN_POINTS": "5", "WEBHOOK_PARAMETER": "/cost/webhook"}
        with patch.dict(os.environ, env), patch.object(prices.boto3, "client") as client, \
             patch.object(prices, "ondemand_price", return_value=Decimal("0.5")), \
             patch.object(prices, "spot_prices", return_value=self.current("0.3")), \
             patch.object(prices, "post_slack") as send:
            client.return_value.get_parameter.return_value = {"Parameter": {"Value": "secret-url"}}
            result = prices.handler({}, None)
            self.assertEqual(result, {"sent": True, "recommendation": "SPOT"})
            self.assertEqual(send.call_args.args[0], "secret-url")
            client.return_value.get_parameter.assert_called_once_with(Name="/cost/webhook", WithDecryption=True)


if __name__ == "__main__":
    unittest.main()
