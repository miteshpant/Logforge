"""
AWS CloudTrail from its S3 bucket (enterprise plan 2.2).

CloudTrail writes gzipped JSON files of {"Records": [...]} under
  [prefix/]AWSLogs/[o-org/]ACCOUNT/CloudTrail/REGION/YYYY/MM/DD/
with names that sort by time within one region folder. The connector finds
the accounts and regions, and keeps the last file read in each, so a late
region doesn't hide behind another's newer files.
"""

from __future__ import annotations

import asyncio
import gzip
import ipaddress
import json
from datetime import timedelta
from typing import Any, Dict, List, Optional, Tuple

from .base import Connector, ConnectorError, Context, Field_, Page, _get

FILES_PER_STREAM = 20


def _is_ip(value: str) -> bool:
    try:
        ipaddress.ip_address(value)
        return True
    except ValueError:
        return False


class CloudTrail(Connector):
    kind, title, service = "aws_cloudtrail", "AWS CloudTrail (S3)", "cloudtrail"
    description = "Management (and data) events from the S3 bucket a CloudTrail trail delivers to."
    fields = [
        Field_("bucket", "S3 bucket"),
        Field_("prefix", "Key prefix", required=False, default="", help="The trail's S3 key prefix, if it has one."),
        Field_("region", "Bucket region", required=False, default="us-east-1"),
        Field_("access_key_id", "Access key ID", help="An IAM user or role key with s3:ListBucket and s3:GetObject on the bucket."),
        Field_("secret_access_key", "Secret access key", secret=True),
        Field_("session_token", "Session token", secret=True, required=False),
        Field_("endpoint_url", "S3 endpoint", required=False, default="", help="Only for S3-compatible storage."),
        Field_("start_days", "Days of history on first run", required=False, default=1),
    ]

    def client(self, ctx: Context):
        import boto3
        from botocore.config import Config

        endpoint = (ctx.config.get("endpoint_url") or "").strip() or None
        if endpoint:
            from integrations.actions import ActionError, check_url

            try:
                check_url(endpoint)
            except ActionError as e:
                raise ConnectorError(str(e).replace("integrations", "connectors")) from None
        return boto3.client("s3", region_name=ctx.config.get("region") or "us-east-1", endpoint_url=endpoint,
                            aws_access_key_id=ctx.config["access_key_id"],
                            aws_secret_access_key=ctx.secrets["secret_access_key"],
                            aws_session_token=ctx.secrets.get("session_token") or None,
                            config=Config(retries={"max_attempts": 3}, connect_timeout=10, read_timeout=30))

    @staticmethod
    def _folders(s3, bucket: str, prefix: str) -> List[str]:
        out, token = [], None
        while True:
            kw = {"Bucket": bucket, "Prefix": prefix, "Delimiter": "/"}
            if token:
                kw["ContinuationToken"] = token
            page = s3.list_objects_v2(**kw)
            out += [p["Prefix"] for p in page.get("CommonPrefixes") or []]
            if not page.get("IsTruncated"):
                return out
            token = page.get("NextContinuationToken")

    def streams(self, s3, bucket: str, prefix: str) -> List[str]:
        """Every .../ACCOUNT/CloudTrail/REGION/ folder."""
        base = f"{prefix.strip('/')}/AWSLogs/" if prefix.strip("/") else "AWSLogs/"
        accounts = []
        for folder in self._folders(s3, bucket, base):
            name = folder[len(base):].strip("/")
            accounts += self._folders(s3, bucket, folder) if name.startswith("o-") else [folder]
        regions = []
        for account in accounts:
            regions += self._folders(s3, bucket, f"{account}CloudTrail/")
        return regions

    def read(self, s3, bucket: str, folder: str, after: str) -> Tuple[List[Dict[str, Any]], Optional[str], bool]:
        page = s3.list_objects_v2(Bucket=bucket, Prefix=folder, StartAfter=after, MaxKeys=FILES_PER_STREAM)
        keys = [o["Key"] for o in page.get("Contents") or [] if o["Key"].endswith(".json.gz")]
        records = []
        for key in keys:
            body = s3.get_object(Bucket=bucket, Key=key)["Body"].read()
            try:
                records += json.loads(gzip.decompress(body)).get("Records") or []
            except (OSError, ValueError) as e:
                raise ConnectorError(f"{key} isn't a CloudTrail file: {e}") from None
        last = (page.get("Contents") or [{}])[-1].get("Key") if page.get("Contents") else None
        return records, last, bool(page.get("IsTruncated"))

    async def fetch(self, ctx: Context, checkpoint: Dict[str, Any]) -> Page:
        return await asyncio.to_thread(self._fetch, ctx, checkpoint)

    def _fetch(self, ctx: Context, checkpoint: Dict[str, Any]) -> Page:
        from botocore.exceptions import BotoCoreError, ClientError

        bucket, prefix = ctx.config["bucket"], ctx.config.get("prefix") or ""
        start = ctx.now - timedelta(days=float(ctx.config.get("start_days") or 1))
        out, events, more = dict(checkpoint), [], False
        try:
            s3 = self.client(ctx)
            for folder in self.streams(s3, bucket, prefix):
                after = checkpoint.get(folder) or f"{folder}{start:%Y/%m/%d}/"
                records, last, truncated = self.read(s3, bucket, folder, after)
                events += [self.event(r) for r in records]
                if last:
                    out[folder] = last
                more = more or truncated
        except ClientError as e:
            code = _get(e.response, "Error.Code") or "error"
            raise ConnectorError(f"S3 refused ({code}): {_get(e.response, 'Error.Message') or e}",
                                 retry_after=60 if code in ("SlowDown", "Throttling") else None) from None
        except BotoCoreError as e:
            raise ConnectorError(f"S3: {e}") from None
        return Page(events, out, more)

    @staticmethod
    def event(r: Dict[str, Any]) -> Dict[str, Any]:
        who = _get(r, "userIdentity.arn") or _get(r, "userIdentity.principalId") or _get(r, "userIdentity.invokedBy") or ""
        error = r.get("errorCode")
        source = r.get("sourceIPAddress") or ""
        return {
            "ts": r.get("eventTime"), "service": "cloudtrail", "host": r.get("eventSource") or "aws",
            "level": "warn" if error else "info",
            # The raw record, as the aws pack's pipeline expects (one record per event).
            "msg": json.dumps(r, separators=(",", ":"), default=str),
            "user_id": _get(r, "userIdentity.userName") or who, "src_ip": source if _is_ip(source) else "",
            "attrs": {"source": "aws_cloudtrail", "event_name": r.get("eventName"), "event_source": r.get("eventSource"),
                      "action": r.get("eventName"), "outcome": "failure" if error else "success", "error_code": error,
                      "error_message": r.get("errorMessage"), "region": r.get("awsRegion"),
                      "account": r.get("recipientAccountId"), "user_type": _get(r, "userIdentity.type"),
                      "user_agent": r.get("userAgent"), "read_only": r.get("readOnly"), "event_id": r.get("eventID"),
                      "summary": f"{r.get('eventName')} on {r.get('eventSource')} by {who or 'unknown'}"
                                 + (f": {error}" if error else "")},
        }
