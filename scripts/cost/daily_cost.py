"""시간별 CUR 2.0을 한국 날짜로 집계해 Slack에 보낸다. 비밀값은 반환·로그하지 않는다."""

import csv
import gzip
import io
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal, ROUND_DOWN

import boto3
from botocore.config import Config

UTC = timezone.utc
KST = timezone(timedelta(hours=9))
ZERO = Decimal("0")
ADJUSTMENTS = {"Credit", "Refund"}
SDK_CONFIG = Config(connect_timeout=5, read_timeout=25,
                    retries={"mode": "standard", "total_max_attempts": 3})


def timestamp(value):
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("CUR timestamp must include timezone")
    return parsed.astimezone(UTC)


def report_days(now):
    today = now.astimezone(KST).date()
    return [today - timedelta(days=n) for n in (1, 2, 3)]


def required_months(now):
    months = {now.astimezone(UTC).strftime("%Y-%m")}
    for day in report_days(now):
        start = datetime.combine(day, time(), KST).astimezone(UTC)
        months.add(start.strftime("%Y-%m"))
        months.add((start + timedelta(days=1, microseconds=-1)).strftime("%Y-%m"))
    return sorted(months)


def usage_category(row):
    """제품 코드가 아닌 사용 유형으로 분류한다. 모르는 유형은 원문을 보존한다."""
    product = row["line_item_product_code"]
    usage = row.get("line_item_usage_type", "").strip()
    if not usage:
        return f"{product} (세부 사용 유형 수신 대기)"
    # 지역 접두사가 붙어도 같은 과금 항목을 식별한다.
    if product in {"AmazonEC2", "AmazonVPC"}:
        rules = [("NatGateway-Hours", "NAT Gateway 시간 요금"),
                 ("NatGateway-Bytes", "NAT Gateway 데이터 처리"),
                 ("PublicIPv4:InUseAddress", "공인 IPv4 사용 중"),
                 ("PublicIPv4:IdleAddress", "공인 IPv4 미사용"),
                 ("VPN-Usage-Hours:", "Site-to-Site VPN 시간 요금"),
                 ("EBS:Snapshot", "EBS 스냅샷"),
                 ("EBS:Volume", "EBS 볼륨"),
                 ("EBS:", "EBS 기타")]
        for token, label in rules:
            if token in usage:
                return label
        for token, label in [("BoxUsage:", "EC2 인스턴스"), ("SpotUsage:", "EC2 Spot 인스턴스")]:
            if token in usage:
                return f"{label} ({usage.split(token, 1)[1]})"
    if "DataTransfer" in usage or "AWS-Out-Bytes" in usage or "AWS-In-Bytes" in usage:
        return f"데이터 전송 ({product} / {usage})"
    if product == "AmazonEKS" and "perCluster" in usage:
        return "EKS 클러스터 시간 요금"
    if product == "AmazonS3":
        if "TimedStorage" in usage:
            return "S3 저장 공간"
        if "Requests-" in usage:
            return f"S3 요청 ({usage})"
    if product == "AmazonDynamoDB":
        for token, label in [("ReadRequestUnits", "DynamoDB 읽기 요청"),
                             ("WriteRequestUnits", "DynamoDB 쓰기 요청"),
                             ("TimedPITRStorage", "DynamoDB PITR 백업 저장"),
                             ("TimedStorage", "DynamoDB 저장 공간")]:
            if token in usage:
                return label
    return f"{product} / {usage}"


def aggregate(rows, account, now):
    days = {day.isoformat(): {"cost": ZERO, "rows": 0, "services": defaultdict(lambda: ZERO)}
            for day in report_days(now)}
    month = now.astimezone(UTC).strftime("%Y-%m")
    totals = {"before": ZERO, "credit": ZERO, "refund": ZERO, "after": ZERO, "rows": 0}
    unallocated = 0
    row_count = 0
    for row in rows:
        row_count += 1
        if row["line_item_usage_account_id"] != account:
            continue
        if row["line_item_currency_code"] != "USD":
            raise ValueError("Unexpected billing currency")
        raw = row.get("line_item_net_unblended_cost") or row["line_item_unblended_cost"]
        cost = Decimal(raw)
        if not cost.is_finite():
            raise ValueError("Invalid CUR amount")
        kind = row["line_item_line_item_type"]
        billing_month = timestamp(row["bill_billing_period_start_date"]).strftime("%Y-%m")
        if billing_month == month:
            totals["rows"] += 1
            totals["after"] += cost
            totals[{"Credit": "credit", "Refund": "refund"}.get(kind, "before")] += cost
        # 월 단위 크레딧·환불·정액 비용을 임의로 하루에 배분하지 않는다.
        if kind in ADJUSTMENTS:
            continue
        start = timestamp(row["line_item_usage_start_date"])
        end = timestamp(row["line_item_usage_end_date"])
        if end <= start or end - start > timedelta(hours=1):
            unallocated += 1
            continue
        key = start.astimezone(KST).date().isoformat()
        if key in days:
            boundary = datetime.combine(start.astimezone(KST).date() + timedelta(days=1), time(), KST)
            if end > boundary:
                raise ValueError("CUR interval crosses Korean day boundary")
            days[key]["cost"] += cost
            days[key]["rows"] += 1
            days[key]["services"][usage_category(row)] += cost
    return {"days": days, "month": month, "monthly": totals, "unallocated": unallocated, "row_count": row_count}


def manifest_files(value, bucket, prefix):
    """manifest가 참조한 CSV만 사용한다. 디렉터리 전체를 합쳐 중복 집계하지 않는다."""
    found = set()

    def visit(item):
        if isinstance(item, dict):
            for child in item.values():
                visit(child)
        elif isinstance(item, list):
            for child in item:
                visit(child)
        elif isinstance(item, str) and item.endswith(".csv.gz"):
            key = item
            if key.startswith("s3://"):
                parsed = urllib.parse.urlsplit(key)
                if parsed.netloc != bucket:
                    raise ValueError("Manifest references another bucket")
                key = parsed.path.lstrip("/")
            if not key.startswith(prefix + "/data/") or ".." in key.split("/"):
                raise ValueError("Unexpected manifest data path")
            found.add(key)

    visit(value)
    if not found:
        raise ValueError("Manifest has no CSV data files")
    if len(found) > 100:
        raise ValueError("Export exceeds daily reader file limit")
    return sorted(found)


def load_reports(s3, bucket, export_name, now):
    prefix = f"cur/{export_name}"
    manifests = []
    missing = []
    files = []
    for month in required_months(now):
        metadata = f"{prefix}/metadata/BILLING_PERIOD={month}/"
        candidates = []
        for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=metadata):
            for obj in page.get("Contents", []):
                # 실행별 하위 manifest와 최신 고정 manifest를 동시에 읽지 않는다.
                tail = obj["Key"][len(metadata):]
                if "/" not in tail and tail.lower().endswith("manifest.json"):
                    candidates.append(obj)
        if not candidates:
            missing.append(month)
            continue
        latest = max(candidates, key=lambda obj: obj["LastModified"])
        with s3.get_object(Bucket=bucket, Key=latest["Key"])["Body"] as body:
            manifest = json.loads(body.read(2 * 1024 * 1024))
        keys = manifest_files(manifest, bucket, prefix)
        files.extend(keys)
        manifests.append({"month": month, "updated": latest["LastModified"]})
    return iter_csv_rows(s3, bucket, files), manifests, missing


def iter_csv_rows(s3, bucket, files):
    total_bytes = 0
    row_count = 0
    for key in files:
        response = s3.get_object(Bucket=bucket, Key=key)
        with response["Body"] as body:
            total_bytes += response["ContentLength"]
            if total_bytes > 64 * 1024 * 1024:
                raise ValueError("Export exceeds daily reader compressed size limit")
            with gzip.GzipFile(fileobj=body) as compressed:
                text = io.TextIOWrapper(compressed, encoding="utf-8-sig", newline="")
                for row in csv.DictReader(text):
                    row_count += 1
                    if row_count > 200000:
                        raise ValueError("Export exceeds daily reader row limit")
                    yield row


def money(amount):
    rounded = amount.quantize(Decimal("0.01"))
    if rounded == ZERO:
        rounded = ZERO
    return f"${rounded:,.2f}"


def cost_summary(services):
    """전체 비용을 고정 다섯 항목에 빠짐없이 합친다."""
    groups = dict.fromkeys(["GPU", "EKS", "CPU", "네트워크", "기타"], ZERO)
    network = ("NAT Gateway", "Site-to-Site VPN", "공인 IPv4", "데이터 전송",
               "AmazonVPC /", "AmazonCloudFront /", "AmazonRoute53 /", "AWSELB /")
    for name, value in services.items():
        if name.startswith("EC2") and "인스턴스 (" in name:
            instance = name.split("(", 1)[1]
            group = "GPU" if instance.startswith(("g", "p")) else "CPU"
        elif name.startswith("EKS 클러스터"):
            group = "EKS"
        elif name.startswith(network):
            group = "네트워크"
        else:
            group = "기타"
        groups[group] += value
    return list(groups.items())


def displayed_costs(services):
    """센트 단위 잔여분을 배분해 표시 항목의 합과 총합을 맞춘다."""
    raw = cost_summary(services)
    cents = [value.quantize(Decimal("0.01"), rounding=ROUND_DOWN) for _, value in raw]
    total = sum((value for _, value in raw), ZERO).quantize(Decimal("0.01"))
    delta = int((total - sum(cents, ZERO)) * 100)
    order = sorted(range(len(raw)), key=lambda i: raw[i][1] - cents[i], reverse=delta > 0)
    for index in order[:abs(delta)]:
        cents[index] += Decimal("0.01") if delta > 0 else Decimal("-0.01")
    return [(name, value) for (name, _), value in zip(raw, cents)]


def cost_table(services):
    def bold(text):
        return {"type": "rich_text", "elements": [{"type": "rich_text_section", "elements": [
            {"type": "text", "text": text, "style": {"bold": True}}]}]}
    values = displayed_costs(services)
    rows = [[bold("항목"), bold("비용 (USD)")]]
    rows.extend([[{"type": "raw_text", "text": name}, {"type": "raw_text", "text": money(value)}]
                 for name, value in values])
    rows.append([bold("합계"), bold(money(sum((value for _, value in values), ZERO)))])
    return {"type": "table", "column_settings": [{"align": "left"}, {"align": "right"}], "rows": rows}


def render(result, manifests, missing, now):
    day, item = next(iter(result["days"].items()))
    title = f"AWS 일일 비용 · {day}"
    if not item["rows"]:
        return title + "\n집계 대기"
    values = displayed_costs(item["services"])
    return "\n".join([title, *(f"{name}: {money(value)}" for name, value in values),
                       "합계: " + money(item["cost"])])


def render_blocks(result):
    day, item = next(iter(result["days"].items()))
    blocks = [{"type": "header", "text": {"type": "plain_text", "text": f"AWS 일일 비용 · {day}"}}]
    if item["rows"]:
        blocks.append(cost_table(item["services"]))
    else:
        blocks.append({"type": "section", "text": {"type": "plain_text", "text": "집계 대기"}})
    return blocks


def post_slack(url, text, blocks=None):
    parsed = urllib.parse.urlsplit(url)
    if (parsed.scheme != "https" or parsed.netloc != "hooks.slack.com"
            or not parsed.path.startswith("/services/") or parsed.query or parsed.fragment):
        raise ValueError("Invalid Slack webhook configuration")
    payload = {"text": text}
    if blocks is not None:
        payload["blocks"] = blocks
    request = urllib.request.Request(url, data=json.dumps(payload, ensure_ascii=False).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            if response.status != 200 or response.read(100).strip() != b"ok":
                raise RuntimeError("Slack rejected daily report")
    except (urllib.error.URLError, TimeoutError):
        # 예외의 URL/응답에는 비밀값이 포함될 수 있어 원본을 로그에 남기지 않는다.
        raise RuntimeError("Slack delivery failed; inspect channel and retry manually") from None


def handler(event, context):
    now = datetime.now(UTC)
    s3 = boto3.client("s3", config=SDK_CONFIG)
    rows, manifests, missing = load_reports(s3, os.environ["COST_BUCKET"], os.environ["EXPORT_NAME"], now)
    result = aggregate(rows, os.environ["ACCOUNT_ID"], now)
    text = render(result, manifests, missing, now)
    blocks = render_blocks(result)
    if event.get("dry_run") is True:
        return {"sent": False, "text": text, "blocks": blocks, "row_count": result["row_count"]}
    ssm = boto3.client("ssm", config=SDK_CONFIG)
    url = ssm.get_parameter(Name=os.environ["WEBHOOK_PARAMETER"], WithDecryption=True)["Parameter"]["Value"]
    post_slack(url, text, blocks=blocks)
    return {"sent": True, "row_count": result["row_count"], "missing_months": missing}
