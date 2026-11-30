"""
Objects in S3, announced on an SQS queue (enterprise plan 2.1 receivers,
2.2 sources): CloudTrail, VPC Flow Logs, ALB access logs, or any JSON-lines
or text files, as soon as they are written instead of by listing the bucket.

The bucket sends "object created" notifications to the queue directly, through
SNS, or through EventBridge; all three are understood. GuardDuty and Security
Hub findings an EventBridge rule sends to the queue are events themselves
(service aws_findings, one per finding; the aws-security pack maps them). Each fetch receives up
to ten messages, reads the objects they name (gzip or plain), and returns their
events. The messages are deleted only once the broker holds the events (the
page's `ack`); until then they stay hidden for VISIBILITY seconds and then come
back, so a crash re-reads an object rather than losing it. The queue's own
redrive policy (a dead-letter queue) catches an object that keeps failing.

No checkpoint is needed: the queue is the cursor.
"""

from __future__ import annotations

import asyncio
import gzip
import json
import re
from typing import Any, Dict, Iterator, List, Optional, Tuple
from urllib.parse import unquote_plus

from .aws import CloudTrail
from .base import Connector, ConnectorError, Context, Field_, Page, _get

MESSAGES = 10                  # SQS's most per receive
VISIBILITY = 300               # seconds a received message stays hidden
MAX_OBJECT = 256 * 1024 ** 2   # bytes, decompressed
FORMATS = ["auto", "cloudtrail", "vpcflow", "alb", "json_lines", "lines"]
SERVICES = {"cloudtrail": "cloudtrail", "vpcflow": "vpcflow", "alb": "alb"}


def detect_format(key: str) -> str:
    if "/CloudTrail/" in key or key.endswith("_CloudTrail.json.gz"):
        return "cloudtrail"
    if "/vpcflowlogs/" in key:
        return "vpcflow"
    if "/elasticloadbalancing/" in key:
        return "alb"
    if re.search(r"\.(jsonl|ndjson)(\.gz)?$", key):
        return "json_lines"
    return "lines"


def objects_in(body: str) -> Tuple[List[Tuple[str, str]], bool]:
    """(bucket, key) pairs a message names, and whether it is a test event to drop."""
    try:
        doc = json.loads(body)
    except ValueError:
        return [], False
    if isinstance(doc, dict) and doc.get("Type") == "Notification" and isinstance(doc.get("Message"), str):
        return objects_in(doc["Message"])  # through SNS
    if not isinstance(doc, dict):
        return [], False
    if doc.get("Event") == "s3:TestEvent":
        return [], True
    if doc.get("source") == "aws.s3" and isinstance(doc.get("detail"), dict):  # EventBridge
        bucket, key = _get(doc, "detail.bucket.name"), _get(doc, "detail.object.key")
        return ([(bucket, key)] if bucket and key else []), False
    found = []
    for record in doc.get("Records") or []:
        if not str(record.get("eventName") or "").startswith("ObjectCreated"):
            continue
        bucket, key = _get(record, "s3.bucket.name"), _get(record, "s3.object.key")
        if bucket and key:
            found.append((bucket, unquote_plus(key)))  # S3 notifications URL-encode keys
    return found, False


# EventBridge events that are the data themselves (not an S3 object to fetch), by source.
INLINE_SOURCES = {"aws.guardduty": "aws_findings", "aws.securityhub": "aws_findings"}


def inline_events(body: str) -> List[Dict[str, Any]]:
    """GuardDuty and Security Hub findings an EventBridge rule sends to the queue (directly or through SNS):
    one event per finding (a Security Hub event can carry several)."""
    try:
        doc = json.loads(body)
    except ValueError:
        return []
    if isinstance(doc, dict) and doc.get("Type") == "Notification" and isinstance(doc.get("Message"), str):
        return inline_events(doc["Message"])
    if not isinstance(doc, dict) or doc.get("source") not in INLINE_SOURCES or not isinstance(doc.get("detail"), dict):
        return []
    service = INLINE_SOURCES[doc["source"]]
    findings = doc["detail"].get("findings")
    parts = [dict(doc, detail=dict(doc["detail"], findings=[f])) for f in findings if isinstance(f, dict)] \
        if isinstance(findings, list) else [doc]
    return [{"ts": doc.get("time"), "service": service, "host": str(doc.get("account") or "aws"),
             "level": "info", "msg": json.dumps(part, separators=(",", ":")), "attrs": {}} for part in parts]


def _lines(data: bytes) -> Iterator[str]:
    for line in data.decode("utf-8", errors="replace").splitlines():
        if line.strip():
            yield line.rstrip("\r")


class S3Sqs(Connector):
    kind, title, service = "aws_s3_sqs", "AWS S3 via SQS", "s3"
    description = ("Files written to S3 (CloudTrail, VPC Flow Logs, ALB access logs, JSON lines or text), read as soon "
                   "as the bucket's notifications reach an SQS queue.")
    fields = [
        Field_("queue_url", "SQS queue URL", help="The queue the bucket's ObjectCreated notifications go to "
                                                  "(directly, through SNS or through EventBridge)."),
        Field_("region", "Region", required=False, default="us-east-1"),
        Field_("format", "Format", required=False, default="auto",
               help="auto (from the key: CloudTrail, vpcflowlogs, elasticloadbalancing), cloudtrail, vpcflow, alb, "
                    "json_lines or lines"),
        Field_("service", "Service", required=False, default="",
               help="The service events are stored under (a pack's service). Default: cloudtrail, vpcflow, alb, or s3."),
        Field_("key_pattern", "Key pattern", required=False, default="",
               help="Only objects whose key matches this regular expression (others are acknowledged and skipped)."),
        Field_("access_key_id", "Access key ID",
               help="With sqs:ReceiveMessage, sqs:DeleteMessage and sqs:ChangeMessageVisibility on the queue, "
                    "and s3:GetObject on the bucket (and kms:Decrypt if it is encrypted with a KMS key)."),
        Field_("secret_access_key", "Secret access key", secret=True),
        Field_("session_token", "Session token", secret=True, required=False),
        Field_("endpoint_url", "Endpoint", required=False, default="", help="Only for S3/SQS-compatible services."),
    ]

    def validate(self, config, secrets) -> None:
        super().validate(config, secrets)
        if (config.get("format") or "auto") not in FORMATS:
            raise ValueError(f"S3 via SQS: format must be one of {', '.join(FORMATS)}")
        if config.get("key_pattern"):
            try:
                re.compile(config["key_pattern"])
            except re.error as e:
                raise ValueError(f"S3 via SQS: key pattern: {e}") from None
        if not str(config.get("queue_url") or "").startswith("https://") and not config.get("endpoint_url"):
            raise ValueError("S3 via SQS: the queue URL must start with https://")

    def clients(self, ctx: Context):
        import boto3
        from botocore.config import Config

        from integrations.actions import ActionError, check_url

        endpoint = (ctx.config.get("endpoint_url") or "").strip() or None
        try:  # botocore sends to the queue URL's host: both are the tenant's choice
            for url in filter(None, (endpoint, ctx.config.get("queue_url"))):
                check_url(url)
        except ActionError as e:
            raise ConnectorError(str(e).replace("integrations", "connectors")) from None
        kw = dict(region_name=ctx.config.get("region") or "us-east-1", endpoint_url=endpoint,
                  aws_access_key_id=ctx.config["access_key_id"], aws_secret_access_key=ctx.secrets["secret_access_key"],
                  aws_session_token=ctx.secrets.get("session_token") or None,
                  config=Config(retries={"max_attempts": 3}, connect_timeout=10, read_timeout=60))
        return boto3.client("sqs", **kw), boto3.client("s3", **kw)

    async def fetch(self, ctx: Context, checkpoint: Dict[str, Any]) -> Page:
        return await asyncio.to_thread(self._fetch, ctx)

    def _fetch(self, ctx: Context) -> Page:
        from botocore.exceptions import BotoCoreError, ClientError

        queue = ctx.config["queue_url"]
        pattern = re.compile(ctx.config["key_pattern"]) if ctx.config.get("key_pattern") else None
        try:
            sqs, s3 = self.clients(ctx)
            got = sqs.receive_message(QueueUrl=queue, MaxNumberOfMessages=MESSAGES, VisibilityTimeout=VISIBILITY,
                                      WaitTimeSeconds=1).get("Messages") or []
            events: List[Dict[str, Any]] = []
            done: List[str] = []
            for message in got:
                events += inline_events(message.get("Body") or "")
                found, _test = objects_in(message.get("Body") or "")
                for bucket, key in found:
                    if pattern and not pattern.search(key):
                        continue
                    events += self.read_object(ctx, s3, bucket, key)
                done.append(message["ReceiptHandle"])  # unrecognised messages too, or they'd come back forever
        except ClientError as e:
            code = _get(e.response, "Error.Code") or "error"
            raise ConnectorError(f"AWS refused ({code}): {_get(e.response, 'Error.Message') or e}",
                                 retry_after=60 if code in ("SlowDown", "Throttling", "RequestThrottled") else None) from None
        except BotoCoreError as e:
            raise ConnectorError(f"AWS: {e}") from None

        async def ack() -> None:
            await asyncio.to_thread(self.delete, sqs, queue, done)

        return Page(events, {}, more=len(got) == MESSAGES, ack=ack if done else None)

    @staticmethod
    def delete(sqs, queue: str, handles: List[str]) -> None:
        for i in range(0, len(handles), 10):
            entries = [{"Id": str(n), "ReceiptHandle": h} for n, h in enumerate(handles[i:i + 10])]
            failed = sqs.delete_message_batch(QueueUrl=queue, Entries=entries).get("Failed") or []
            if failed:
                raise ConnectorError(f"SQS didn't delete {len(failed)} message(s): {failed[0].get('Message')}")

    def read_object(self, ctx: Context, s3, bucket: str, key: str) -> List[Dict[str, Any]]:
        fmt = ctx.config.get("format") or "auto"
        if fmt == "auto":
            fmt = detect_format(key)
        if fmt == "cloudtrail" and "CloudTrail-Digest" in key:
            return []  # integrity digests, not events
        head = s3.head_object(Bucket=bucket, Key=key)
        if int(head.get("ContentLength") or 0) > MAX_OBJECT:
            return [self.skipped(bucket, key, f"larger than {MAX_OBJECT // 1024 ** 2} MB")]
        data = s3.get_object(Bucket=bucket, Key=key)["Body"].read()
        if data[:2] == b"\x1f\x8b":
            try:
                data = gzip.decompress(data)
            except OSError as e:
                return [self.skipped(bucket, key, f"not valid gzip: {e}")]
        if len(data) > MAX_OBJECT:
            return [self.skipped(bucket, key, f"larger than {MAX_OBJECT // 1024 ** 2} MB uncompressed")]
        service = (ctx.config.get("service") or "").strip() or SERVICES.get(fmt, "s3")
        source = {"source": "aws_s3_sqs", "s3_bucket": bucket, "s3_key": key}
        if fmt == "cloudtrail":
            try:
                records = json.loads(data).get("Records") or []
            except (ValueError, AttributeError) as e:
                return [self.skipped(bucket, key, f"not a CloudTrail file: {e}")]
            out = [CloudTrail.event(r) for r in records if isinstance(r, dict)]
            for e in out:
                e["service"] = service
                e["attrs"].update(source)
            return out
        events = []
        for line in _lines(data):
            if fmt == "vpcflow" and line.startswith("version "):
                continue  # the header
            if fmt == "alb" and not line[:1].isalpha():
                continue
            event: Dict[str, Any] = {"service": service, "host": bucket, "level": "info", "msg": line,
                                     "attrs": dict(source)}
            if fmt == "json_lines":
                try:
                    doc = json.loads(line)
                except ValueError:
                    doc = None
                if isinstance(doc, dict):
                    ts = doc.get("timestamp") or doc.get("ts") or doc.get("time") or doc.get("@timestamp")
                    if ts:
                        event["ts"] = ts
            elif fmt == "alb":
                parts = line.split(" ")
                if len(parts) > 1:
                    event["ts"] = parts[1]
            events.append(event)
        return events

    @staticmethod
    def skipped(bucket: str, key: str, why: str) -> Dict[str, Any]:
        """An object that can't be read is reported as an event, so it is seen and the queue moves on."""
        return {"service": "logforge-connectors", "host": bucket, "level": "error",
                "msg": f"S3 object s3://{bucket}/{key} skipped: {why}",
                "attrs": {"source": "aws_s3_sqs", "s3_bucket": bucket, "s3_key": key, "reason": why}}
