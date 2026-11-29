"""AWS CloudTrail connector (enterprise plan 2.2) against a real S3 API: the
compose stack's MinIO. Skipped if it isn't running.

    LOGFORGE_TEST_S3=http://localhost:9003 pytest tests/test_cloudtrail_connector.py
"""

import asyncio
import gzip
import json
import os
import sys
import uuid
from datetime import datetime, timezone

import httpx
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "apps", "api"))

from connectors.aws import CloudTrail  # noqa: E402
from connectors.base import ConnectorError, Context  # noqa: E402

NOW = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)
ENDPOINT = os.getenv("LOGFORGE_TEST_S3", "http://localhost:9003")


def record(name, error=None, ip="198.51.100.20", region="eu-west-1", acct="111111111111"):
    r = {"eventTime": "2026-11-28T11:00:00Z", "eventName": name, "eventSource": "iam.amazonaws.com",
         "awsRegion": region, "sourceIPAddress": ip, "recipientAccountId": acct, "eventID": str(uuid.uuid4()),
         "userIdentity": {"type": "IAMUser", "arn": f"arn:aws:iam::{acct}:user/dana", "userName": "dana"},
         "userAgent": "aws-cli/2"}
    if error:
        r.update(errorCode=error, errorMessage="not authorized")
    return r


def test_event_mapping():
    e = CloudTrail.event(record("ConsoleLogin", error="AccessDenied", ip="iam.amazonaws.com"))
    assert e["attrs"]["outcome"] == "failure" and e["level"] == "warn" and e["src_ip"] == ""
    assert e["attrs"]["summary"] == "ConsoleLogin on iam.amazonaws.com by arn:aws:iam::111111111111:user/dana: AccessDenied"
    assert json.loads(e["msg"])["eventName"] == "ConsoleLogin"  # the raw record, for the aws pack
    assert e["service"] == "cloudtrail"
    assert e["user_id"] == "dana" and e["attrs"]["region"] == "eu-west-1"


@pytest.fixture(scope="module")
def bucket():
    import boto3
    from botocore.config import Config

    s3 = boto3.client("s3", endpoint_url=ENDPOINT, aws_access_key_id="minio", aws_secret_access_key="minio123",
                      region_name="us-east-1", config=Config(connect_timeout=2, retries={"max_attempts": 1}))
    name = f"ct-test-{uuid.uuid4().hex[:8]}"
    try:
        s3.create_bucket(Bucket=name)
    except Exception:
        pytest.skip("no S3 (MinIO) reachable")
    yield s3, name
    for obj in s3.list_objects_v2(Bucket=name).get("Contents") or []:
        s3.delete_object(Bucket=name, Key=obj["Key"])
    s3.delete_bucket(Bucket=name)


def put(s3, bucket, key, records):
    s3.put_object(Bucket=bucket, Key=key, Body=gzip.compress(json.dumps({"Records": records}).encode()))


def ctx(bucket):
    return Context(config={"bucket": bucket, "access_key_id": "minio", "endpoint_url": ENDPOINT, "region": "us-east-1"},
                   secrets={"secret_access_key": "minio123"}, http=httpx.AsyncClient(), now=NOW)


def test_reads_every_account_and_region_and_keeps_each_place(bucket, monkeypatch):
    monkeypatch.setenv("LOGFORGE_ALLOW_PRIVATE_INTEGRATIONS", "true")  # MinIO is local
    s3, name = bucket
    a = "AWSLogs/111111111111/CloudTrail/eu-west-1/2026/11/28/"
    b = "AWSLogs/o-abc123/222222222222/CloudTrail/us-east-1/2026/11/28/"
    put(s3, name, a + "111111111111_CloudTrail_eu-west-1_20261128T1100Z_x.json.gz",
        [record("CreateUser"), record("AttachUserPolicy")])
    put(s3, name, b + "222222222222_CloudTrail_us-east-1_20261128T1105Z_y.json.gz",
        [record("ConsoleLogin", error="AccessDenied", region="us-east-1", acct="222222222222")])
    put(s3, name, "AWSLogs/111111111111/CloudTrail/eu-west-1/2026/11/26/old_CloudTrail.json.gz", [record("TooOld")])
    page = asyncio.run(CloudTrail().fetch(ctx(name), {}))
    assert sorted(e["attrs"]["event_name"] for e in page.events) == ["AttachUserPolicy", "ConsoleLogin", "CreateUser"]
    assert set(page.checkpoint) == {"AWSLogs/111111111111/CloudTrail/eu-west-1/",
                                    "AWSLogs/o-abc123/222222222222/CloudTrail/us-east-1/"}
    assert asyncio.run(CloudTrail().fetch(ctx(name), page.checkpoint)).events == []
    # A late file in one region is read, though the other region has newer files.
    put(s3, name, a + "111111111111_CloudTrail_eu-west-1_20261128T1110Z_z.json.gz", [record("DeleteTrail")])
    late = asyncio.run(CloudTrail().fetch(ctx(name), page.checkpoint))
    assert [e["attrs"]["event_name"] for e in late.events] == ["DeleteTrail"]


def test_wrong_credentials_say_so(bucket, monkeypatch):
    monkeypatch.setenv("LOGFORGE_ALLOW_PRIVATE_INTEGRATIONS", "true")
    _, name = bucket
    c = ctx(name)
    c.secrets = {"secret_access_key": "wrong"}
    with pytest.raises(ConnectorError, match="S3 refused"):
        asyncio.run(CloudTrail().fetch(c, {}))


def test_a_private_endpoint_is_refused_by_default(monkeypatch):
    monkeypatch.delenv("LOGFORGE_ALLOW_PRIVATE_INTEGRATIONS", raising=False)
    with pytest.raises(ConnectorError, match="may not call"):
        asyncio.run(CloudTrail().fetch(ctx("any"), {}))
