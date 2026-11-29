"""The syslog receiver (enterprise plan 2.1) over real sockets, against a
fake of the API's batch endpoint; and RFC 5424 structured data."""

import asyncio
import datetime as dt
import os
import socket
import ssl
import sys

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "apps", "api"))

import syslog_receiver as sr  # noqa: E402
from parsers import SyslogParser, split_structured_data  # noqa: E402

RFC3164 = b"<34>Oct 11 22:14:15 gw01 sshd[4242]: Failed password for root from 203.0.113.7 port 22 ssh2"
RFC5424 = (b'<165>1 2026-11-28T10:00:00.003Z fw01 pan - TRAFFIC [meta@32473 action="deny" rule="block \\"x\\" ]"]'
           b' denied 10.0.0.5 -> 198.51.100.1')


def free_port(kind=socket.SOCK_STREAM):
    s = socket.socket(socket.AF_INET, kind)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class FakeApi:
    def __init__(self, fail_first=0):
        self.batches, self.fail_first, self.headers = [], fail_first, []

    def handler(self, request):
        self.headers.append(request.headers)
        if self.fail_first:
            self.fail_first -= 1
            return httpx.Response(503, json={"detail": "retry"})
        import json
        self.batches.append(json.loads(request.content)["logs"])
        return httpx.Response(202, json={"status": "accepted"})

    @property
    def events(self):
        return [e for b in self.batches for e in b]


def receiver(api, **kw):
    return sr.Receiver("http://api:8080", "lf_test", http=httpx.AsyncClient(transport=httpx.MockTransport(api.handler)), **kw)


async def wait_for(condition, seconds=10):
    deadline = asyncio.get_running_loop().time() + seconds
    while not condition():
        assert asyncio.get_running_loop().time() < deadline, "timed out"
        await asyncio.sleep(0.05)


def test_structured_data_with_escapes_and_spaces():
    sd_text, sd, msg = split_structured_data('[meta@1 a="x y" b="q\\"]\\\\"][x@2 c="1"] the message')
    assert sd == {"meta@1": {"a": "x y", "b": 'q"]\\'}, "x@2": {"c": "1"}} and msg == "the message"
    assert split_structured_data("- plain") == ("-", {}, "plain")
    log = SyslogParser().parse(RFC5424.decode())
    assert log.msg == "denied 10.0.0.5 -> 198.51.100.1"
    assert log.attrs["sd"] == {"meta@32473": {"action": "deny", "rule": 'block "x" ]'}}


def test_framing_octet_counted_and_newline_split_across_reads():
    f = sr.Framer()
    msg = b"<13>1 - h app - - - hello world"
    out = f.feed(str(len(msg)).encode() + b" " + msg[:10])
    assert out == []
    out = f.feed(msg[10:] + b"<13>Oct  1 10:00:00 h app: one\n<13>Oct  1 10:00:01 h app: tw")
    assert out == [msg, b"<13>Oct  1 10:00:00 h app: one"]
    assert f.feed(b"o\r\n") == [b"<13>Oct  1 10:00:01 h app: two"]


def test_a_date_ahead_of_now_is_last_year():
    now = dt.datetime(2026, 1, 1, 0, 5, tzinfo=dt.timezone.utc)
    event = sr.to_event(SyslogParser(), b"<13>Dec 31 23:59:00 h app: late", "192.0.2.1", now=now)
    assert event["ts"].startswith("2025-12-31") and event["attrs"]["syslog_peer"] == "192.0.2.1"


def test_udp_and_tcp_reach_the_api_with_the_key():
    async def go():
        api = FakeApi()
        r = receiver(api, pipeline="pan-os")
        udp, tcp = free_port(socket.SOCK_DGRAM), free_port()
        servers = await sr.serve(r, udp=udp, tcp=tcp, host="127.0.0.1")
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.sendto(RFC3164, ("127.0.0.1", udp))
        _, writer = await asyncio.open_connection("127.0.0.1", tcp)
        writer.write(str(len(RFC5424)).encode() + b" " + RFC5424 + b"<13>Oct 11 22:14:16 gw01 app: newline framed\n")
        await writer.drain()
        writer.close()
        await wait_for(lambda: len(api.events) == 3)
        for s_ in servers[1:]:
            s_.close()
        servers[0].cancel()
        return api

    api = asyncio.run(go())
    by_host = {e["host"]: e for e in api.events}
    assert by_host["gw01"]["service"] in ("sshd", "app") and by_host["fw01"]["attrs"]["sd"]["meta@32473"]["action"] == "deny"
    sshd = [e for e in api.events if e["service"] == "sshd"][0]
    assert sshd["src_ip"] == "203.0.113.7" and sshd["attrs"]["syslog_peer"] == "127.0.0.1"
    assert api.headers[0]["Authorization"] == "Bearer lf_test" and api.headers[0]["X-Logforge-Pipeline"] == "pan-os"


@pytest.fixture(scope="module")
def tls_files(tmp_path_factory):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(days=1))
            .not_valid_after(now + dt.timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
            .sign(key, hashes.SHA256()))
    d = tmp_path_factory.mktemp("tls")
    (d / "cert.pem").write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    (d / "key.pem").write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                  serialization.NoEncryption()))
    return d / "cert.pem", d / "key.pem"


def test_tls_listener(tls_files):
    cert, key = tls_files

    async def go():
        api = FakeApi()
        r = receiver(api)
        server_ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        server_ctx.load_cert_chain(cert, key)
        port = free_port()
        servers = await sr.serve(r, tls=port, tls_context=server_ctx, host="127.0.0.1")
        client_ctx = ssl.create_default_context(cafile=str(cert))
        _, writer = await asyncio.open_connection("127.0.0.1", port, ssl=client_ctx, server_hostname="localhost")
        writer.write(RFC3164 + b"\n")
        await writer.drain()
        writer.close()
        await wait_for(lambda: len(api.events) == 1)
        servers[1].close()
        servers[0].cancel()
        return api

    assert asyncio.run(go()).events[0]["msg"].startswith("Failed password for root")


def test_an_unavailable_api_is_retried_and_nothing_is_lost(monkeypatch):
    real_sleep = asyncio.sleep

    async def fast_sleep(_):
        await real_sleep(0)

    async def go():
        api = FakeApi(fail_first=3)
        r = receiver(api)
        for i in range(1200):
            await r.admit(b"<13>Oct 11 22:14:15 h app: m%d" % i, "192.0.2.9")
        monkeypatch.setattr(sr.asyncio, "sleep", fast_sleep)
        while r.queue:
            await r.flush_once()
        return api, r

    api, r = asyncio.run(go())
    assert len(api.events) == 1200 and r.stats["failed_posts"] == 3 and r.stats["dropped"] == 0
    assert [len(b) for b in api.batches] == [500, 500, 200]


def test_udp_drops_the_oldest_when_the_queue_is_full_and_counts_them():
    r = receiver(FakeApi(), queue_size=3)
    for i in range(5):
        r.offer(b"m%d" % i, "192.0.2.1", udp=True)
    assert [m for m, _, _ in r.queue] == [b"m2", b"m3", b"m4"] and r.stats["dropped"] == 2
