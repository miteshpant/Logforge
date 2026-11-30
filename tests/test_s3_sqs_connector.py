"""S3-via-SQS connector (enterprise plan 2.1/2.2): notifications sent
directly, through SNS and through EventBridge; CloudTrail, VPC Flow, ALB and
JSON-lines objects; messages deleted only after the events are queued.

SQS and S3 are fakes here; with the compose stack's MinIO running, one test
also reads real objects from it (LOGFORGE_TEST_S3, default localhost:9003)."""

import asyncio
import gzip
import json
import os
import sys
import uuid
from datetime import datetime, timezone

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "apps", "api"))

from connectors import aws_sqs  # noqa: E402
from connectors.aws_sqs import S3Sqs, detect_format, objects_in  # noqa: E402
from connectors.base import ConnectorError, Context  # noqa: E402
from connectors.runner import ConnectorRunner  # noqa: E402

NOW = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)
QUEUE = "https://sqs.eu-west-1.amazonaws.com/111111111111/logs"
CONFIG = {"queue_url": QUEUE, "region": "eu-west-1", "access_key_id": "AKIAEXAMPLE"}
SECRETS = {"secret_access_key": "x"}
CT_KEY = "AWSLogs/111111111111/CloudTrail/eu-west-1/2026/11/28/111111111111_CloudTrail_eu-west-1_20261128T1100Z_abc.json.gz"
VPC_KEY = "AWSLogs/111111111111/vpcflowlogs/eu-west-1/2026/11/28/111111111111_vpcflowlogs_eu-west-1_fl-1_20261128T1100Z_x.log.gz"
ALB_KEY = "AWSLogs/111111111111/elasticloadbalancing/eu-west-1/2026/11/28/111111111111_elasticloadbalancing_eu-west-1_app.web.1_20261128T1100Z_10.0.0.1_x.log.gz"


@pytest.fixture(autouse=True)
def public_urls(monkeypatch):
    import integrations.actions as actions

    monkeypatch.setattr(actions, "check_url", lambda url: url)


def s3_event(bucket, key):
    return json.dumps({"Records": [{"eventSource": "aws:s3", "eventName": "ObjectCreated:Put",
                                    "s3": {"bucket": {"name": bucket}, "object": {"key": key.replace(" ", "+")}}}]})


def via_sns(body):
    return json.dumps({"Type": "Notification", "TopicArn": "arn:aws:sns:eu-west-1:1:t", "Message": body})


def via_eventbridge(bucket, key):
    return json.dumps({"source": "aws.s3", "detail-type": "Object Created",
                       "detail": {"bucket": {"name": bucket}, "object": {"key": key}}})


def ct_file(*names):
    return gzip.compress(json.dumps({"Records": [
        {"eventTime": "2026-11-28T11:00:00Z", "eventName": n, "eventSource": "iam.amazonaws.com",
         "awsRegion": "eu-west-1", "sourceIPAddress": "198.51.100.20", "eventID": str(uuid.uuid4()),
         "userIdentity": {"type": "IAMUser", "arn": "arn:aws:iam::1:user/dana", "userName": "dana"}} for n in names]}).encode())


class FakeSqs:
    def __init__(self, bodies):
        self.messages = [{"MessageId": str(i), "ReceiptHandle": f"h{i}", "Body": b} for i, b in enumerate(bodies)]
        self.deleted, self.received = [], 0

    def receive_message(self, QueueUrl, MaxNumberOfMessages, VisibilityTimeout, WaitTimeSeconds):
        assert QueueUrl == QUEUE and MaxNumberOfMessages <= 10
        self.received += 1
        live = [m for m in self.messages if m["ReceiptHandle"] not in self.deleted]
        return {"Messages": live[:MaxNumberOfMessages]}

    def delete_message_batch(self, QueueUrl, Entries):
        assert len(Entries) <= 10
        self.deleted += [e["ReceiptHandle"] for e in Entries]
        return {"Successful": [{"Id": e["Id"]} for e in Entries]}


class FakeS3:
    def __init__(self, objects):
        self.objects = objects

    def head_object(self, Bucket, Key):
        return {"ContentLength": len(self.objects[(Bucket, Key)])}

    def get_object(self, Bucket, Key):
        import io

        return {"Body": io.BytesIO(self.objects[(Bucket, Key)])}


def connector(sqs, s3):
    c = S3Sqs()
    c.clients = lambda ctx: (sqs, s3)
    return c


def ctx(config=None):
    return Context(config={**CONFIG, **(config or {})}, secrets=SECRETS, http=None, now=NOW)


def run(coro):
    return asyncio.run(coro)


def test_notifications_direct_sns_and_eventbridge_and_test_events():
    assert objects_in(s3_event("b", "a/my file.log")) == ([("b", "a/my file.log")], False)
    assert objects_in(via_sns(s3_event("b", "k"))) == ([("b", "k")], False)
    assert objects_in(via_eventbridge("b", "k")) == ([("b", "k")], False)
    assert objects_in(json.dumps({"Service": "Amazon S3", "Event": "s3:TestEvent"})) == ([], True)
    deleted = json.dumps({"Records": [{"eventName": "ObjectRemoved:Delete", "s3": {"bucket": {"name": "b"}, "object": {"key": "k"}}}]})
    assert objects_in(deleted) == ([], False) and objects_in("not json") == ([], False)
    assert detect_format(CT_KEY) == "cloudtrail" and detect_format(VPC_KEY) == "vpcflow"
    assert detect_format(ALB_KEY) == "alb" and detect_format("app/x.jsonl.gz") == "json_lines"
    assert detect_format("app/x.log") == "lines"


def test_reads_each_format_and_deletes_only_after_ack():
    vpc = b"version account-id interface-id srcaddr dstaddr srcport dstport protocol packets bytes start end action log-status\n" \
          b"2 111111111111 eni-1 203.0.113.14 10.0.1.5 51000 22 6 10 840 1764327600 1764327660 ACCEPT OK\n"
    alb = (b'https 2026-11-28T11:00:01.000000Z app/web/1 198.51.100.7:4433 10.0.0.5:80 0.001 0.002 0.000 200 200 '
           b'120 512 "GET https://shop.example:443/ HTTP/1.1" "curl/8" - - arn - "-" "-" "-" 0 2026-11-28T11:00:00Z "forward" "-" "-"\n')
    objects = {("trail", CT_KEY): ct_file("ConsoleLogin", "CreateUser"), ("flows", VPC_KEY): gzip.compress(vpc),
               ("lb", ALB_KEY): gzip.compress(alb),
               ("app", "events/a.jsonl"): b'{"ts": "2026-11-28T11:05:00Z", "event": "signup"}\nnot json\n'}
    sqs = FakeSqs([s3_event("trail", CT_KEY), via_sns(s3_event("flows", VPC_KEY)), via_eventbridge("lb", ALB_KEY),
                   s3_event("app", "events/a.jsonl"), json.dumps({"Event": "s3:TestEvent"})])
    page = run(connector(sqs, FakeS3(objects)).fetch(ctx({"service": ""}), {}))
    by_service = {}
    for e in page.events:
        by_service.setdefault(e["service"], []).append(e)
    assert [json.loads(e["msg"])["eventName"] for e in by_service["cloudtrail"]] == ["ConsoleLogin", "CreateUser"]
    assert by_service["cloudtrail"][0]["attrs"]["s3_key"] == CT_KEY
    assert [e["msg"] for e in by_service["vpcflow"]] == [vpc.decode().splitlines()[1]]  # header skipped
    assert by_service["alb"][0]["ts"] == "2026-11-28T11:00:01.000000Z"
    assert [e.get("ts") for e in by_service["s3"]] == ["2026-11-28T11:05:00Z", None]
    assert sqs.deleted == [] and page.more is False  # nothing deleted before the broker has the events
    run(page.ack())
    assert sqs.deleted == ["h0", "h1", "h2", "h3", "h4"]  # the test event too


def test_service_override_key_pattern_and_unreadable_objects(monkeypatch):
    objects = {("b", "keep/a.log"): b"line one\nline two\n", ("b", "skip/b.log"): b"nope\n",
               ("b", "keep/broken.gz"): b"\x1f\x8bnot gzip", ("b", "keep/big.log"): b"x"}
    monkeypatch.setattr(aws_sqs, "MAX_OBJECT", 0)
    sqs = FakeSqs([s3_event("b", k) for _, k in objects])
    page = run(connector(sqs, FakeS3(objects)).fetch(ctx({"service": "myapp", "key_pattern": "^keep/"}), {}))
    assert all(e["service"] in ("myapp", "logforge-connectors") for e in page.events)
    errors = [e for e in page.events if e["level"] == "error"]
    assert errors and all("skipped" in e["msg"] for e in errors)  # reported, and the queue moves on
    assert not any("nope" in e["msg"] for e in page.events)


def test_a_full_receive_asks_for_more_and_the_runner_deletes_after_publishing():
    objects = {("b", f"k{i}.log"): f"event {i}\n".encode() for i in range(12)}
    sqs = FakeSqs([s3_event("b", f"k{i}.log") for i in range(12)])
    published = []

    async def publish(tenant, events):
        assert sqs.deleted == [] or len(published) >= 1  # the first page isn't deleted before it is queued
        published.append([e["msg"] for e in events])
        return True

    class Store:
        state = None

        def write_state(self, tenant, cid, state):
            Store.state = state

    import connectors.runner as runner_mod

    c = connector(sqs, FakeS3(objects))
    original = runner_mod.get_connector
    runner_mod.get_connector = lambda kind: c
    try:
        result = run(ConnectorRunner(Store(), publish=publish, http=object()).run(
            {"id": "c1", "tenant_id": "t1", "kind": "aws_s3_sqs", "config": CONFIG, "secrets": SECRETS}, None, NOW))
    finally:
        runner_mod.get_connector = original
    assert result["error"] is None and result["events"] == 12
    assert sum(len(p) for p in published) == 12 and len(sqs.deleted) == 12 and sqs.received == 2


def test_a_failed_publish_deletes_nothing():
    sqs = FakeSqs([s3_event("b", "k.log")])
    c = connector(sqs, FakeS3({("b", "k.log"): b"event\n"}))

    async def publish(tenant, events):
        return False

    class Store:
        def write_state(self, *a):
            pass

    import connectors.runner as runner_mod

    original = runner_mod.get_connector
    runner_mod.get_connector = lambda kind: c
    try:
        result = run(ConnectorRunner(Store(), publish=publish, http=object()).run(
            {"id": "c1", "tenant_id": "t1", "kind": "aws_s3_sqs", "config": CONFIG, "secrets": SECRETS}, None, NOW))
    finally:
        runner_mod.get_connector = original
    assert "could not be queued" in result["error"] and sqs.deleted == []


def test_aws_errors_and_validation():
    from botocore.exceptions import ClientError

    class Throttled(FakeSqs):
        def receive_message(self, **kw):
            raise ClientError({"Error": {"Code": "RequestThrottled", "Message": "slow down"}}, "ReceiveMessage")

    with pytest.raises(ConnectorError) as e:
        run(connector(Throttled([]), FakeS3({})).fetch(ctx(), {}))
    assert e.value.retry_after == 60 and "RequestThrottled" in str(e.value)
    c = S3Sqs()
    with pytest.raises(ValueError, match="format"):
        c.validate({**CONFIG, "format": "xml"}, SECRETS)
    with pytest.raises(ValueError, match="key pattern"):
        c.validate({**CONFIG, "key_pattern": "("}, SECRETS)
    with pytest.raises(ValueError, match="https"):
        c.validate({**CONFIG, "queue_url": "http://10.0.0.1/q"}, SECRETS)
    c.validate(CONFIG, SECRETS)
    from connectors.sources import _all

    assert "aws_s3_sqs" in _all()


def test_reads_real_objects_from_minio():
    import boto3
    from botocore.config import Config

    endpoint = os.getenv("LOGFORGE_TEST_S3", "http://localhost:9003")
    s3 = boto3.client("s3", endpoint_url=endpoint, aws_access_key_id="minio", aws_secret_access_key="minio123",
                      region_name="us-east-1", config=Config(connect_timeout=2, retries={"max_attempts": 1}))
    bucket = f"sqs-test-{uuid.uuid4().hex[:8]}"
    try:
        s3.create_bucket(Bucket=bucket)
    except Exception:
        pytest.skip("no S3 (MinIO) reachable")
    try:
        s3.put_object(Bucket=bucket, Key=CT_KEY, Body=ct_file("StopLogging"))
        sqs = FakeSqs([s3_event(bucket, CT_KEY)])
        c = S3Sqs()
        c.clients = lambda ctx: (sqs, s3)
        page = run(c.fetch(ctx(), {}))
        assert [json.loads(e["msg"])["eventName"] for e in page.events] == ["StopLogging"]
    finally:
        for obj in s3.list_objects_v2(Bucket=bucket).get("Contents") or []:
            s3.delete_object(Bucket=bucket, Key=obj["Key"])
        s3.delete_bucket(Bucket=bucket)


def test_guardduty_and_security_hub_findings_arrive_on_the_queue_themselves():
    """EventBridge rules for aws.guardduty and aws.securityhub send the findings, not S3 objects: they are
    events (service aws_findings), one per Security Hub finding, directly or through SNS."""
    from connectors.aws_sqs import inline_events

    gd = json.dumps({"source": "aws.guardduty", "detail-type": "GuardDuty Finding", "account": "111122223333",
                     "time": "2026-11-28T11:00:00Z", "detail": {"id": "f1", "type": "Recon:EC2/PortProbeUnprotectedPort"}})
    sh = json.dumps({"source": "aws.securityhub", "detail-type": "Security Hub Findings - Imported",
                     "time": "2026-11-28T11:01:00Z", "account": "111122223333",
                     "detail": {"findings": [{"Id": "a"}, {"Id": "b"}]}})
    [one] = inline_events(gd)
    assert (one["service"], one["ts"], one["host"]) == ("aws_findings", "2026-11-28T11:00:00Z", "111122223333")
    assert json.loads(one["msg"])["detail"]["id"] == "f1"
    assert [json.loads(e["msg"])["detail"]["findings"][0]["Id"] for e in inline_events(via_sns(sh))] == ["a", "b"]
    assert inline_events(s3_event("b", "k")) == [] and inline_events(via_eventbridge("b", "k")) == []
    assert inline_events("not json") == []

    sqs = FakeSqs([gd, s3_event("app", "events/a.jsonl")])
    page = run(connector(sqs, FakeS3({("app", "events/a.jsonl"): b'{"event": "x"}\n'})).fetch(ctx({"service": ""}), {}))
    assert sorted(e["service"] for e in page.events) == ["aws_findings", "s3"]
    run(page.ack())
    assert sqs.deleted == ["h0", "h1"]
