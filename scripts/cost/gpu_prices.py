"""GPU 인스턴스의 AZ별 Spot·온디맨드 공개 단가를 비교한다. 배포·노드 변경은 하지 않는다."""
import json
import os
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from daily_cost import KST, post_slack

SDK = Config(connect_timeout=5, read_timeout=10,
             retries={"mode": "standard", "total_max_attempts": 2})
ZERO = Decimal("0")
HUNDRED = Decimal("100")


class PriceUnavailable(ValueError):
    pass


def number(value):
    try:
        result = Decimal(str(value))
    except InvalidOperation:
        raise PriceUnavailable("가격·운영 기준 형식 오류") from None
    if not result.is_finite():
        raise PriceUnavailable("유효하지 않은 가격·운영 기준")
    return result


def ondemand_price(client, region, instance_type, now):
    filters = {"regionCode": region, "instanceType": instance_type, "operatingSystem": "Linux",
               "tenancy": "Shared", "preInstalledSw": "NA", "capacitystatus": "Used",
               "productFamily": "Compute Instance"}
    prices = set()
    pages = client.get_paginator("get_products").paginate(
        ServiceCode="AmazonEC2", Filters=[{"Type": "TERM_MATCH", "Field": k, "Value": v}
                                         for k, v in filters.items()])
    for page in pages:
        for raw in page["PriceList"]:
            product = json.loads(raw)
            for term in product.get("terms", {}).get("OnDemand", {}).values():
                effective = datetime.fromisoformat(term["effectiveDate"].replace("Z", "+00:00"))
                if effective > now:
                    continue
                for dim in term["priceDimensions"].values():
                    if dim.get("unit") == "Hrs" and dim.get("beginRange") == "0" and dim.get("endRange") == "Inf":
                        prices.add(number(dim.get("pricePerUnit", {}).get("USD", "NaN")))
    if len(prices) != 1 or next(iter(prices), ZERO) <= ZERO:
        raise PriceUnavailable("온디맨드 USD 시간당 단가를 하나로 확정할 수 없음")
    return prices.pop()


def spot_prices(client, instance_type, zones, now):
    latest = {}
    # API는 시작 시각 직전의 마지막 변경도 반환한다. 오래 유지된 가격을 누락으로 오판하지 않는다.
    pages = client.get_paginator("describe_spot_price_history").paginate(
        InstanceTypes=[instance_type], ProductDescriptions=["Linux/UNIX"],
        StartTime=now, EndTime=now)
    for page in pages:
        for row in page["SpotPriceHistory"]:
            zone, timestamp = row["AvailabilityZone"], row["Timestamp"]
            if (zone not in zones or row["InstanceType"] != instance_type
                    or row["ProductDescription"] != "Linux/UNIX" or timestamp > now):
                continue
            price = number(row["SpotPrice"])
            if price <= ZERO:
                raise PriceUnavailable("Spot 단가가 0 이하임")
            old = latest.get(zone)
            if old is None or timestamp > old["effective"]:
                latest[zone] = {"price": price, "effective": timestamp}
            elif timestamp == old["effective"] and price != old["price"]:
                raise PriceUnavailable("동일 시각 Spot 단가가 서로 다름")
    if set(latest) != set(zones):
        raise PriceUnavailable("필수 AZ의 Spot 단가가 일부 누락됨")
    return latest


def compare(od, spot, counts, test_hours, extra_hours, margin_points):
    t, w, margin = map(number, (test_hours, extra_hours, margin_points))
    if t <= ZERO or w < ZERO or margin < ZERO:
        raise PriceUnavailable("테스트 시간·추가 손실 시간·여유값 범위 오류")
    threshold = w / (t + w) + margin / HUNDRED
    if threshold >= 1 or not counts or any(type(n) is not int or n <= 0 for n in counts.values()):
        raise PriceUnavailable("추천 기준 또는 노드 수 오류")
    od_total = od * sum(counts.values())
    spot_total = sum((spot[zone]["price"] * count for zone, count in counts.items()), ZERO)
    discount = 1 - spot_total / od_total
    return {"ondemand_hourly": od_total, "spot_hourly": spot_total,
            "saving_hourly": od_total - spot_total, "discount": discount,
            "test_hours": t, "extra_hours": w, "margin_points": margin,
            "threshold": threshold, "break_even": w / (t + w),
            "recommendation": "SPOT" if discount >= threshold else "ON_DEMAND"}


def usd(value, places=4):
    return f"${value:,.{places}f}"


def render(counts, result):
    t = result["test_hours"]
    mode = "Spot" if result["recommendation"] == "SPOT" else "온디맨드"
    return "\n".join([
        f"GPU {sum(counts.values())}대·{t}시간 기준 현재 가격 비교는:",
        "",
        f"• *Spot: {usd(result['spot_hourly'] * t, 2)}*",
        f"• *온디맨드: {usd(result['ondemand_hourly'] * t, 2)}*",
        f"• *할인율 {result['discount'] * HUNDRED:.1f}% → 전체 {mode} 추천*",
    ])


def handler(event, context):
    now = datetime.now(timezone.utc)
    region, instance_type = os.environ["PRICE_REGION"], os.environ["INSTANCE_TYPE"]
    counts = json.loads(os.environ["AZ_NODE_COUNTS"])
    try:
        pricing = boto3.client("pricing", region_name="us-east-1", config=SDK)
        ec2 = boto3.client("ec2", region_name=region, config=SDK)
        od = ondemand_price(pricing, region, instance_type, now)
        spot = spot_prices(ec2, instance_type, counts, now)
        result = compare(od, spot, counts, os.environ["TEST_HOURS"], os.environ["EXTRA_HOURS"], os.environ["MARGIN_POINTS"])
        text = render(counts, result)
        recommendation = result["recommendation"]
    except (PriceUnavailable, ClientError, BotoCoreError):
        # API 실패를 0원/온디맨드 추천으로 처리하지 않고 오류 원문·비밀값도 보내지 않는다.
        text = ("*DevOops GPU 가격 비교 — 조회 실패*\n"
                f"조회: {now.astimezone(KST):%Y-%m-%d %H:%M} KST\n"
                "필수 가격을 확정하지 못해 비용 비교·구매 추천을 보류합니다. 권한·API·가격 응답을 확인하세요.")
        recommendation = None
    if event.get("dry_run") is True:
        return {"sent": False, "text": text, "recommendation": recommendation}
    ssm = boto3.client("ssm", region_name=region, config=SDK)
    url = ssm.get_parameter(Name=os.environ["WEBHOOK_PARAMETER"], WithDecryption=True)["Parameter"]["Value"]
    post_slack(url, text)
    return {"sent": True, "recommendation": recommendation}
