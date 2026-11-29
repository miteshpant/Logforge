"""
Syslog receiver (enterprise plan 2.1): `python -m syslog_receiver`.

Listens for syslog (RFC 3164 and RFC 5424) on UDP, TCP and TLS, parses each
message, and posts batches to the API's POST /v1/ingest/logs/batch with an
ingest key, so the tenant, pipelines, detection, storage and the ingest meter
are exactly those of any other ingest. docs/syslog.md.

    LOGFORGE_API_URL=http://api:8080            where to send
    LOGFORGE_INGEST_KEY=lf_...                  an API key with logs:write
    LOGFORGE_SYSLOG_UDP=5514                    ports; empty or 0 = off
    LOGFORGE_SYSLOG_TCP=5514
    LOGFORGE_SYSLOG_TLS=6514                    with ..._TLS_CERT and ..._TLS_KEY
    LOGFORGE_SYSLOG_PIPELINE=name               optional: an ingest pipeline
                                                (e.g. one that parses CEF/LEEF)

TCP accepts both framings of RFC 6587: octet counting ("LEN SP MSG") and a
newline after each message. A message over 64 KiB is cut there.

Delivery: TCP senders are slowed (their reads paused) while the API can't
take batches, so nothing they sent is dropped; UDP has no such channel, so
when the queue is full (LOGFORGE_SYSLOG_QUEUE, 100,000 messages) the oldest
UDP messages are dropped and counted (GET /stats on the health port).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import ssl
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Any, Deque, Dict, List, Optional, Tuple

import httpx

logger = logging.getLogger("syslog_receiver")

MAX_MESSAGE = 64 * 1024
BATCH = 500
FLUSH_SECONDS = 1.0


def _parser():
    from parsers import SyslogParser

    return SyslogParser()


class Framer:
    """Splits a TCP byte stream into syslog messages (RFC 6587)."""

    def __init__(self) -> None:
        self.buffer = b""

    def feed(self, data: bytes) -> List[bytes]:
        self.buffer += data
        out = []
        while self.buffer:
            head = self.buffer[:12]
            space = head.find(b" ")
            if space > 0 and head[:space].isdigit():  # octet counting
                length = int(head[:space])
                if len(self.buffer) < space + 1 + length:
                    if length > MAX_MESSAGE and len(self.buffer) > space + 1 + MAX_MESSAGE:
                        out.append(self.buffer[space + 1:space + 1 + MAX_MESSAGE])
                        self.buffer = b""
                    break
                out.append(self.buffer[space + 1:space + 1 + length])
                self.buffer = self.buffer[space + 1 + length:]
                continue
            newline = self.buffer.find(b"\n")
            if newline < 0:
                if len(self.buffer) > MAX_MESSAGE:
                    out.append(self.buffer[:MAX_MESSAGE])
                    self.buffer = b""
                break
            out.append(self.buffer[:newline])
            self.buffer = self.buffer[newline + 1:]
        return [m.rstrip(b"\r") for m in out if m.strip()]


def to_event(parser, raw: bytes, peer: str, now: Optional[datetime] = None) -> Dict[str, Any]:
    """One message as a LogEntry-shaped dict for the batch endpoint."""
    text = raw[:MAX_MESSAGE].decode("utf-8", errors="replace").strip()
    log = parser.parse(text)
    data = log.model_dump(mode="json") if hasattr(log, "model_dump") else dict(log)
    for key in ("customer_id", "ingested_at", "parser_version"):
        data.pop(key, None)
    now = now or datetime.now(timezone.utc)
    ts = data.get("ts")
    if ts:  # RFC 3164 has no year: a date ahead of now is from last year
        parsed = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        if parsed - now > timedelta(days=1):
            data["ts"] = parsed.replace(year=parsed.year - 1).isoformat()
    attrs = data.get("attrs") or {}
    attrs["syslog_peer"] = peer
    data["attrs"] = attrs
    if not data.get("host"):
        data["host"] = peer
    if not data.get("msg"):
        data["msg"] = text or "(empty)"
    return data


class Receiver:
    def __init__(self, api_url: str, key: str, pipeline: str = "", queue_size: int = 100_000,
                 http: Optional[httpx.AsyncClient] = None):
        self.api_url, self.key, self.pipeline = api_url.rstrip("/"), key, pipeline
        self.queue: Deque[Tuple[bytes, str, bool]] = deque()
        self.queue_size = queue_size
        self.space = asyncio.Event()
        self.space.set()
        self.http = http or httpx.AsyncClient(timeout=30)
        self.parser = _parser()
        self.stats = {"received": 0, "sent": 0, "dropped": 0, "failed_posts": 0, "parse_errors": 0}

    # -- intake -------------------------------------------------------------
    def offer(self, raw: bytes, peer: str, udp: bool) -> None:
        self.stats["received"] += 1
        if len(self.queue) >= self.queue_size:
            if not udp:  # TCP waits in admit(): this is only reached by UDP
                return
            self.queue.popleft()
            self.stats["dropped"] += 1
        self.queue.append((raw, peer, udp))
        if len(self.queue) >= self.queue_size:
            self.space.clear()

    async def admit(self, raw: bytes, peer: str) -> None:
        """TCP: wait for room (backpressure) instead of dropping."""
        while len(self.queue) >= self.queue_size:
            self.space.clear()
            await self.space.wait()
        self.offer(raw, peer, udp=False)

    # -- delivery -----------------------------------------------------------
    def _take(self) -> List[Dict[str, Any]]:
        batch = []
        while self.queue and len(batch) < BATCH:
            raw, peer, _ = self.queue.popleft()
            try:
                batch.append(to_event(self.parser, raw, peer))
            except Exception:
                self.stats["parse_errors"] += 1
                batch.append({"service": "syslog", "host": peer, "level": "info",
                              "msg": raw[:MAX_MESSAGE].decode("utf-8", errors="replace"),
                              "attrs": {"syslog_peer": peer, "parser": "unparsed"}})
        if len(self.queue) < self.queue_size:
            self.space.set()
        return batch

    async def post(self, batch: List[Dict[str, Any]]) -> bool:
        headers = {"Authorization": f"Bearer {self.key}"}
        if self.pipeline:
            headers["X-Logforge-Pipeline"] = self.pipeline
        try:
            r = await self.http.post(f"{self.api_url}/v1/ingest/logs/batch", json={"logs": batch}, headers=headers)
        except httpx.HTTPError as e:
            logger.warning("syslog: API unreachable: %s", e)
            return False
        if r.status_code in (200, 202):
            return True
        logger.warning("syslog: API answered %s: %s", r.status_code, r.text[:200])
        return False

    async def flush_once(self) -> int:
        batch = self._take()
        if not batch:
            return 0
        delay = 1.0
        while not await self.post(batch):  # keep the batch; TCP senders wait meanwhile
            self.stats["failed_posts"] += 1
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30)
        self.stats["sent"] += len(batch)
        return len(batch)

    async def run_flusher(self) -> None:
        while True:
            if not await self.flush_once() or len(self.queue) < BATCH:
                await asyncio.sleep(FLUSH_SECONDS)

    # -- listeners ----------------------------------------------------------
    async def handle_tcp(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peer = (writer.get_extra_info("peername") or ("?",))[0]
        framer = Framer()
        try:
            while data := await reader.read(65536):
                for message in framer.feed(data):
                    await self.admit(message, peer)
            if framer.buffer.strip():
                await self.admit(framer.buffer.rstrip(b"\r\n"), peer)
        except (ConnectionError, asyncio.IncompleteReadError, ssl.SSLError):
            pass
        finally:
            writer.close()


class _Udp(asyncio.DatagramProtocol):
    def __init__(self, receiver: Receiver):
        self.receiver = receiver

    def datagram_received(self, data: bytes, addr) -> None:
        for line in data.split(b"\n"):
            if line.strip():
                self.receiver.offer(line.rstrip(b"\r"), addr[0], udp=True)


async def serve(receiver: Receiver, udp: int = 0, tcp: int = 0, tls: int = 0, tls_context=None,
                host: str = "0.0.0.0", health: int = 0) -> List[Any]:
    """Start the listeners; returns them (and the flusher task)."""
    loop = asyncio.get_running_loop()
    started: List[Any] = [asyncio.create_task(receiver.run_flusher())]
    if udp:
        transport, _ = await loop.create_datagram_endpoint(lambda: _Udp(receiver), local_addr=(host, udp))
        started.append(transport)
    if tcp:
        started.append(await asyncio.start_server(receiver.handle_tcp, host, tcp, limit=MAX_MESSAGE * 2))
    if tls:
        started.append(await asyncio.start_server(receiver.handle_tcp, host, tls, ssl=tls_context,
                                                  limit=MAX_MESSAGE * 2))
    if health:
        async def stats(reader, writer):
            await reader.readline()
            body = json.dumps({**receiver.stats, "queued": len(receiver.queue)}).encode()
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
                         + str(len(body)).encode() + b"\r\nConnection: close\r\n\r\n" + body)
            await writer.drain()
            writer.close()

        started.append(await asyncio.start_server(stats, host, health))
    return started


def _port(name: str) -> int:
    value = os.getenv(name, "").strip()
    return int(value) if value.isdigit() else 0


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    key = os.getenv("LOGFORGE_INGEST_KEY", "")
    if not key.startswith("lf_"):
        raise SystemExit("LOGFORGE_INGEST_KEY must be an API key with logs:write (lf_...)")
    tls_context = None
    tls = _port("LOGFORGE_SYSLOG_TLS")
    if tls:
        tls_context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        tls_context.load_cert_chain(os.environ["LOGFORGE_SYSLOG_TLS_CERT"], os.environ["LOGFORGE_SYSLOG_TLS_KEY"])
    receiver = Receiver(os.getenv("LOGFORGE_API_URL", "http://api:8080"), key, os.getenv("LOGFORGE_SYSLOG_PIPELINE", ""),
                        int(os.getenv("LOGFORGE_SYSLOG_QUEUE", "100000")))
    await serve(receiver, udp=_port("LOGFORGE_SYSLOG_UDP"), tcp=_port("LOGFORGE_SYSLOG_TCP"), tls=tls,
                tls_context=tls_context, health=_port("LOGFORGE_SYSLOG_HEALTH") or 8514)
    logger.info("syslog receiver: udp=%s tcp=%s tls=%s -> %s", _port("LOGFORGE_SYSLOG_UDP"),
                _port("LOGFORGE_SYSLOG_TCP"), tls, receiver.api_url)
    await asyncio.Event().wait()


if __name__ == "__main__":
    asyncio.run(main())
