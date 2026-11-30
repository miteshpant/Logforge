"""
Posting batches to POST /v1/ingest/logs/batch with an ingest key: shared by
the receivers that run beside the API (syslog_receiver, kafka_receiver), so
their events take exactly the path of any other ingest (tenant from the key,
pipelines, detection, storage, the ingest meter).
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

import httpx

logger = logging.getLogger("ingest_client")


class IngestClient:
    def __init__(self, api_url: str, key: str, pipeline: str = "", http: Optional[httpx.AsyncClient] = None,
                 name: str = "receiver"):
        self.api_url, self.key, self.pipeline, self.name = api_url.rstrip("/"), key, pipeline, name
        self.http = http or httpx.AsyncClient(timeout=30)

    async def post(self, batch: List[Dict[str, Any]]) -> bool:
        """True once the API accepted the batch (it is then durable in the broker)."""
        headers = {"Authorization": f"Bearer {self.key}"}
        if self.pipeline:
            headers["X-Logforge-Pipeline"] = self.pipeline
        try:
            r = await self.http.post(f"{self.api_url}/v1/ingest/logs/batch", json={"logs": batch}, headers=headers)
        except httpx.HTTPError as e:
            logger.warning("%s: API unreachable: %s", self.name, e)
            return False
        if r.status_code in (200, 202):
            return True
        logger.warning("%s: API answered %s: %s", self.name, r.status_code, r.text[:200])
        return False


def require_key(key: str) -> str:
    if not key.startswith("lf_"):
        raise SystemExit("LOGFORGE_INGEST_KEY must be an API key with logs:write (lf_...)")
    return key
