"""Ingest metering for the free tier (LICENSING.md): decompressed bytes of
successful ingest requests, per tenant and day."""

import gzip
from datetime import date

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

import ingest_meter
from request_decompression import RequestDecompressionMiddleware


def app_with(recorder):
    app = FastAPI()

    @app.post("/v1/ingest/logs/batch")
    async def batch(request: Request):
        body = await request.body()
        if b"bad" in body:
            raise HTTPException(400, "bad")
        return {"ok": True}

    @app.post("/v1/query/search")
    async def search(request: Request):
        await request.body()
        return {}

    app.add_middleware(ingest_meter.IngestMeterMiddleware, recorder=recorder)
    app.add_middleware(RequestDecompressionMiddleware)  # outer: the meter sees inflated bytes
    return TestClient(app)


def test_successful_ingest_is_counted_decompressed_per_tenant():
    m = ingest_meter.IngestMeter()
    api = app_with(m)
    body = b'{"logs": [' + b'{"msg": "x"},' * 999 + b'{"msg": "x"}]}'
    api.post("/v1/ingest/logs/batch", content=body, headers={"X-Customer-ID": "acme"})
    api.post("/v1/ingest/logs/batch", content=gzip.compress(body),
             headers={"X-Customer-ID": "acme", "Content-Encoding": "gzip"})
    api.post("/v1/ingest/logs/batch", content=b"bad", headers={"X-Customer-ID": "acme"})
    api.post("/v1/query/search", content=b"x" * 100, headers={"X-Customer-ID": "acme"})
    api.post("/v1/ingest/logs/batch", content=b"{}", headers={"X-Customer-ID": "other"})
    counts = m.drain()
    acme = next(v for (t, _), v in counts.items() if t == "acme")
    assert acme == (2 * len(body), 2)  # gzip counted inflated; the 400 and the query not at all
    assert next(v for (t, _), v in counts.items() if t == "other") == (2, 1)


def test_metered_paths():
    assert ingest_meter.metered("/v1/ingest/otlp", "POST")
    assert ingest_meter.metered("/v1/observability/metrics/ingest", "POST")
    assert not ingest_meter.metered("/v1/ingest/logs", "GET")
    assert not ingest_meter.metered("/v1/ingestion-stats", "POST")
    assert not ingest_meter.metered("/v1/observability/traces/search", "POST")


class FlakyClient:
    def __init__(self, fail):
        self.fail, self.rows = fail, []

    def insert(self, table, rows, column_names):
        if self.fail:
            raise ConnectionError("down")
        self.rows += rows


def test_a_failed_flush_keeps_the_counts():
    m = ingest_meter.IngestMeter()
    m.record("acme", 100, date(2026, 11, 28))
    with pytest.raises(ConnectionError):
        m.flush(FlakyClient(True))
    m.record("acme", 50, date(2026, 11, 28))
    ok = FlakyClient(False)
    assert m.flush(ok) == 1 and ok.rows == [[date(2026, 11, 28), "acme", 150, 2]]
    assert m.flush(ok) == 0
