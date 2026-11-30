"""Windows Event Forwarding receiver (enterprise plan 2.1 receivers).

The SOAP messages below follow MS-WSMV and what WinRM sends for
source-initiated subscriptions (UTF-16 bodies, events as CDATA, bookmarks in
the header); they are written from the specification, not captured from a
Windows host. The last test runs the real server over TLS with client
certificates.
"""

import asyncio
import json
import socket
import ssl
import sys
import threading
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "apps" / "api"))

import wef_receiver as wef  # noqa: E402

S, A, W, P = (wef.NS[k] for k in ("s", "a", "w", "p"))
EV = wef.NS["ev"]
MACHINE = "WS-044.acme.local"

FAILED_LOGON = f"""<Event xmlns="{EV}"><System><Provider Name="Microsoft-Windows-Security-Auditing" Guid="{{54849625-5478-4994-A5BA-3E3B0328C30D}}"/>
<EventID>4625</EventID><Version>0</Version><Level>0</Level><Task>12544</Task><Opcode>0</Opcode><Keywords>0x8010000000000000</Keywords>
<TimeCreated SystemTime="2026-11-19T09:40:01.1234567Z"/><EventRecordID>88121</EventRecordID><Correlation/>
<Execution ProcessID="652" ThreadID="1376"/><Channel>Security</Channel><Computer>DC01.acme.local</Computer><Security/></System>
<EventData><Data Name="SubjectUserSid">S-1-0-0</Data><Data Name="SubjectUserName">-</Data><Data Name="TargetUserName">administrator</Data>
<Data Name="TargetDomainName">ACME</Data><Data Name="Status">0xc000006d</Data><Data Name="LogonType">3</Data>
<Data Name="IpAddress">203.0.113.61</Data><Data Name="IpPort">50110</Data></EventData>
<RenderingInfo Culture="en-US"><Message>An account failed to log on.</Message><Level>Information</Level></RenderingInfo></Event>"""

SYSMON_PROCESS = f"""<Event xmlns="{EV}"><System><Provider Name="Microsoft-Windows-Sysmon" Guid="{{5770385F-C22A-43E0-BF4C-06F5698FFBD9}}"/>
<EventID>1</EventID><Version>5</Version><Level>4</Level><Task>1</Task><Opcode>0</Opcode><Keywords>0x8000000000000000</Keywords>
<TimeCreated SystemTime="2026-11-19T10:20:00.1200000Z"/><EventRecordID>5512</EventRecordID><Correlation/>
<Execution ProcessID="3012" ThreadID="4100"/><Channel>Microsoft-Windows-Sysmon/Operational</Channel><Computer>WS-044.acme.local</Computer>
<Security UserID="S-1-5-18"/></System><EventData><Data Name="UtcTime">2026-11-19 10:20:00.120</Data><Data Name="ProcessId">6120</Data>
<Data Name="Image">C:\\Windows\\System32\\WindowsPowerShell\\v1.0\\powershell.exe</Data>
<Data Name="CommandLine">powershell.exe -nop -w hidden -enc SQBFAFgAIAAoAE4AZQB3AC0ATwBiAGoAZQBjAHQA</Data><Data Name="User">ACME\\bob</Data>
<Data Name="ParentImage">C:\\Program Files\\Microsoft Office\\root\\Office16\\WINWORD.EXE</Data>
<Data Name="ParentCommandLine">"WINWORD.EXE" /n "C:\\Users\\bob\\Downloads\\invoice.docm"</Data></EventData></Event>"""

LOG_CLEARED = f"""<Event xmlns="{EV}"><System><Provider Name="Microsoft-Windows-Eventlog"/><EventID>1102</EventID>
<TimeCreated SystemTime="2026-11-19T11:00:00.0000000Z"/><EventRecordID>88200</EventRecordID><Channel>Security</Channel>
<Computer>DC01.acme.local</Computer></System><UserData><LogFileCleared xmlns="http://manifests.microsoft.com/win/2004/08/windows/eventlog">
<SubjectUserSid>S-1-5-21-1-2-3-500</SubjectUserSid><SubjectUserName>admin</SubjectUserName><SubjectDomainName>ACME</SubjectDomainName>
</LogFileCleared></UserData></Event>"""


def envelope(action, body="", headers="", to="https://wec.acme.local:5986/wsman/SubscriptionManager/WEC"):
    return (f'<s:Envelope xmlns:s="{S}" xmlns:a="{A}" xmlns:w="{W}" xmlns:p="{P}" '
            f'xmlns:n="http://schemas.xmlsoap.org/ws/2004/09/enumeration"><s:Header>'
            f'<a:To>{to}</a:To><a:Action s:mustUnderstand="true">{action}</a:Action>'
            f'<a:MessageID>uuid:11111111-2222-3333-4444-555555555555</a:MessageID>'
            f'<p:MachineID s:mustUnderstand="false">{MACHINE}</p:MachineID>{headers}</s:Header><s:Body>{body}</s:Body></s:Envelope>')


def enumerate_request():
    return envelope(wef.ACTION["enumerate"], '<n:Enumerate><w:OptimizeEnumeration/><w:MaxElements>32000</w:MaxElements></n:Enumerate>',
                    '<w:ResourceURI>http://schemas.microsoft.com/wbem/wsman/1/SubscriptionManager/Subscription</w:ResourceURI>')


def events_request(events, bookmark=None):
    items = "".join(f'<w:Event Action="http://schemas.dmtf.org/wbem/wsman/1/wsman/Event"><![CDATA[{e}]]></w:Event>' for e in events)
    head = '<w:AckRequested/>'
    if bookmark:
        head += f'<w:Bookmark><BookmarkList><Bookmark Channel="Security" RecordId="{bookmark}" IsCurrent="true"/></BookmarkList></w:Bookmark>'
    return envelope(wef.ACTION["events"], f"<w:Events>{items}</w:Events>", head,
                    to="https://wec.acme.local:5986/wsman/subscriptions/X")


def utf16(text):
    return b"\xff\xfe" + text.encode("utf-16-le")


class FakeClient:
    def __init__(self, ok=True):
        self.ok, self.batches = ok, []

    async def post(self, batch):
        self.batches.append(batch)
        return self.ok


def collector(tmp_path, client=None):
    return wef.Collector("https://wec.acme.local:5986", client or FakeClient(), issuer_thumbprint="ab:cd:ef:01",
                         bookmarks=wef.Bookmarks(str(tmp_path / "bookmarks.json")))


def call(c, path, text, charset="utf-16"):
    body = utf16(text) if charset == "utf-16" else text.encode()
    ctype = "application/soap+xml;charset=UTF-16" if charset == "utf-16" else "application/soap+xml;charset=UTF-8"
    return asyncio.run(c.handle(path, body, ctype))


def parse_reply(payload):
    text, _ = wef.decode(payload, "")
    return ET.fromstring(text)


# -- events as the windows pack reads them -----------------------------------------------

def test_event_xml_becomes_the_windows_packs_json():
    rec = wef.event_to_record(FAILED_LOGON)
    assert (rec["EventID"], rec["Channel"], rec["Hostname"], rec["TargetUserName"], rec["IpAddress"]) == \
        (4625, "Security", "DC01.acme.local", "administrator", "203.0.113.61")
    assert rec["EventTime"] == "2026-11-19T09:40:01.123456Z" and rec["Message"] == "An account failed to log on."
    assert rec["ProviderName"] == "Microsoft-Windows-Security-Auditing" and rec["RecordNumber"] == 88121
    sysmon = wef.event_to_record(SYSMON_PROCESS)
    assert sysmon["Channel"] == "Microsoft-Windows-Sysmon/Operational" and sysmon["Image"].endswith("powershell.exe")
    assert sysmon["UserID"] == "S-1-5-18"
    cleared = wef.event_to_record(LOG_CLEARED)
    assert (cleared["EventID"], cleared["SubjectUserName"]) == (1102, "admin")  # from UserData


def test_the_windows_pack_maps_and_detects_forwarded_events():
    import pack_ci
    from pipeline_processors import ProcessorContext
    from pipeline_store import PipelineRouter
    from source_packs import load_pack

    pack = load_pack(ROOT / "packages" / "packs" / "windows")
    router = PipelineRouter(pack.pipelines)
    ctx = ProcessorContext(tenant_id="t", now=datetime.now(timezone.utc), tables={})
    matches = pack_ci._rule_matcher()
    rules = {r["id"]: r for r in pack.rules}
    out = {}
    for name, xml in [("logon", FAILED_LOGON), ("sysmon", SYSMON_PROCESS), ("cleared", LOG_CLEARED)]:
        doc = {"ts": "2026-11-19T09:40:01Z", "service": "windows", "host": "x", "level": "info",
               "msg": json.dumps(wef.event_to_record(xml)), "attrs": {}}
        result = router.select(doc).pipeline.run(doc, ctx)
        assert result.status != "failed", result.error
        out[name] = result.doc
    assert out["logon"]["attrs"]["ocsf"]["class_uid"] == 3002 and out["logon"]["src_ip"] == "203.0.113.61"
    assert out["sysmon"]["attrs"]["ocsf"]["class_uid"] == 1007
    fired = {rid for rid, rule in rules.items() for doc in out.values() if matches(rule["detection"], doc)}
    assert {"windows-office-spawns-shell", "windows-encoded-powershell", "windows-log-cleared"} <= fired


# -- the WS-Management exchange --------------------------------------------------------------

def test_enumerate_answers_a_subscription_for_this_host(tmp_path):
    c = collector(tmp_path)
    status, payload, ctype = call(c, "/wsman/SubscriptionManager/WEC", enumerate_request())
    assert status == 200 and "UTF-16" in ctype and payload[:2] == b"\xff\xfe"  # the request's encoding
    reply = parse_reply(payload)
    assert reply.find(f"{{{S}}}Header/{{{A}}}RelatesTo").text == "uuid:11111111-2222-3333-4444-555555555555"
    subscribe = reply.find(f".//{{{wef.NS['e']}}}Subscribe")
    notify = subscribe.find(f".//{{{wef.NS['e']}}}NotifyTo/{{{A}}}Address").text
    assert notify == f"https://wec.acme.local:5986/wsman/subscriptions/{c.subscription_id}"
    assert subscribe.find(f".//{{{wef.NS['auth']}}}Thumbprint").text == "ABCDEF01"  # the issuer CA, normalised
    assert "Path=\"Security\"" in ET.tostring(subscribe.find(f"{{{W}}}Filter"), encoding="unicode")
    assert subscribe.find(f"{{{W}}}Bookmark") is None  # a new host
    options = [o.get("Name") for o in reply.iter(f"{{{W}}}Option")]
    assert "ReadExistingEvents" in options and "CDATA" in options


def test_events_are_posted_then_acknowledged_and_the_bookmark_kept(tmp_path):
    client = FakeClient()
    c = collector(tmp_path, client)
    status, payload, _ = call(c, f"/wsman/subscriptions/{c.subscription_id}",
                              events_request([FAILED_LOGON, SYSMON_PROCESS], bookmark=88121))
    assert status == 200
    reply = parse_reply(payload)
    assert reply.find(f"{{{S}}}Header/{{{A}}}Action").text == wef.ACTION["ack"]
    [batch] = client.batches
    assert [json.loads(e["msg"])["EventID"] for e in batch] == [4625, 1]
    assert {e["service"] for e in batch} == {"windows"} and batch[0]["host"] == "DC01.acme.local"
    assert batch[0]["attrs"]["wef_machine"] == MACHINE and batch[1]["ts"] == "2026-11-19T10:20:00.120000Z"
    saved = json.loads((tmp_path / "bookmarks.json").read_text())
    assert 'RecordId="88121"' in saved[MACHINE.lower()] and "ns0" not in saved[MACHINE.lower()]
    # The next enumeration resumes from it, and doesn't read existing events again.
    _, payload, _ = call(c, "/wsman/SubscriptionManager/WEC", enumerate_request())
    reply = parse_reply(payload)
    assert 'RecordId="88121"' in ET.tostring(reply.find(f".//{{{W}}}Bookmark"), encoding="unicode")
    assert "ReadExistingEvents" not in [o.get("Name") for o in reply.iter(f"{{{W}}}Option")]


def test_a_refused_batch_is_not_acknowledged_nor_bookmarked(tmp_path):
    c = collector(tmp_path, FakeClient(ok=False))
    status, _, _ = call(c, "/wsman/subscriptions/X", events_request([FAILED_LOGON], bookmark=1))
    assert status == 503 and not (tmp_path / "bookmarks.json").exists()  # the host sends it again


def test_heartbeats_utf8_bad_input_and_entity_attacks(tmp_path):
    c = collector(tmp_path)
    status, payload, ctype = call(c, "/wsman/subscriptions/X", envelope(wef.ACTION["heartbeat"]), charset="utf-8")
    assert status == 200 and "UTF-8" in ctype and c.stats["heartbeats"] == 1
    bomb = '<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "aaaa"><!ENTITY b "&a;&a;&a;">]><x>&b;</x>'
    assert call(c, "/wsman/subscriptions/X", bomb)[0] == 400
    assert call(c, "/wsman/subscriptions/X", "not xml")[0] == 400
    assert call(c, "/wsman/elsewhere", envelope("urn:unknown"))[0] == 400
    # An unreadable event is counted and skipped; the rest of the batch goes through.
    client = FakeClient()
    c = collector(tmp_path, client)
    assert call(c, "/wsman/subscriptions/X", events_request(["<Event>broken", FAILED_LOGON]))[0] == 200
    assert len(client.batches[0]) == 1 and c.stats["bad_events"] == 1


# -- over TLS with client certificates ---------------------------------------------------------

def _certs(tmp_path):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
    import ipaddress

    now = datetime.now(timezone.utc)

    def make(name, issuer=None, issuer_key=None, ca=False, server=False):
        key = ec.generate_private_key(ec.SECP256R1())
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
        builder = (x509.CertificateBuilder().subject_name(subject).issuer_name(issuer or subject)
                   .public_key(key.public_key()).serial_number(x509.random_serial_number())
                   .not_valid_before(now - timedelta(minutes=5)).not_valid_after(now + timedelta(days=1))
                   .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True))
        if server:
            builder = builder.add_extension(x509.SubjectAlternativeName(
                [x509.DNSName("localhost"), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), critical=False)
            builder = builder.add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        elif not ca:
            builder = builder.add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH]), critical=False)
        cert = builder.sign(issuer_key or key, hashes.SHA256())
        return key, cert

    def write(name, key, cert):
        (tmp_path / f"{name}.key").write_bytes(key.private_bytes(serialization.Encoding.PEM,
                                                                 serialization.PrivateFormat.PKCS8,
                                                                 serialization.NoEncryption()))
        (tmp_path / f"{name}.pem").write_bytes(cert.public_bytes(serialization.Encoding.PEM))

    ca_key, ca_cert = make("Acme WEF CA", ca=True)
    write("ca", ca_key, ca_cert)
    write("server", *make("localhost", ca_cert.subject, ca_key, server=True))
    write("client", *make(MACHINE, ca_cert.subject, ca_key))
    other_key, other_ca = make("Someone else", ca=True)
    write("stranger", *make("intruder", other_ca.subject, other_key))
    return tmp_path


def test_the_server_requires_a_client_certificate_from_the_ca(tmp_path):
    import httpx
    import uvicorn

    certs = _certs(tmp_path)
    client = FakeClient()
    c = wef.Collector("https://localhost", client, issuer_thumbprint=wef.ca_thumbprint(str(certs / "ca.pem")),
                      bookmarks=wef.Bookmarks(str(tmp_path / "b.json")))
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    config = uvicorn.Config(wef.make_app(c), host="127.0.0.1", port=port, log_level="warning",
                            ssl_certfile=str(certs / "server.pem"), ssl_keyfile=str(certs / "server.key"),
                            ssl_ca_certs=str(certs / "ca.pem"), ssl_cert_reqs=ssl.CERT_REQUIRED)
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        for _ in range(100):
            if server.started:
                break
            time.sleep(0.05)
        url = f"https://localhost:{port}"
        headers = {"Content-Type": "application/soap+xml;charset=UTF-16"}

        def tls(cert):
            ctx = ssl.create_default_context(cafile=str(certs / "ca.pem"))
            if cert:
                ctx.load_cert_chain(str(certs / f"{cert}.pem"), str(certs / f"{cert}.key"))
            return httpx.Client(verify=ctx, timeout=10)

        with tls("client") as http:
            r = http.post(f"{url}/wsman/SubscriptionManager/WEC", content=utf16(enumerate_request()), headers=headers)
            assert r.status_code == 200 and b"Subscribe" in r.content.decode("utf-16").encode()
            r = http.post(f"{url}/wsman/subscriptions/{c.subscription_id}",
                          content=utf16(events_request([FAILED_LOGON], bookmark=7)), headers=headers)
            assert r.status_code == 200 and len(client.batches) == 1
            assert http.get(f"{url}/stats").json()["events"] == 1
        for cert in (None, "stranger"):  # no certificate, or one from another CA: the handshake fails
            with tls(cert) as http, pytest.raises((httpx.ConnectError, httpx.ReadError, httpx.RemoteProtocolError)):
                http.post(f"{url}/wsman/SubscriptionManager/WEC", content=utf16(enumerate_request()), headers=headers)
        assert len(client.batches) == 1
    finally:
        server.should_exit = True
        thread.join(timeout=10)
