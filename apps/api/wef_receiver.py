"""
Windows Event Forwarding receiver (enterprise plan 2.1 receivers, docs/wef.md).

A Windows Event Collector for source-initiated subscriptions (MS-WSMV): Windows
hosts, pointed at it by Group Policy ("Configure target Subscription Manager":
Server=https://<host>:5986/wsman/SubscriptionManager/WEC,Refresh=60,IssuerCA=<thumbprint>),
connect over HTTPS with a client certificate issued by your CA, and:

1. Enumerate their subscriptions at /wsman/SubscriptionManager/WEC. The answer
   is one Subscribe message: the event query (a QueryList), where to deliver
   (/wsman/subscriptions/<id>), how often (MaxTime, Heartbeats) and, for a host
   seen before, its last bookmark, so it resumes where it stopped.
2. Post Events (batches of event XML) and Heartbeats there. Events are converted
   to the JSON the windows pack reads (NXLog's field names: EventTime, Hostname,
   EventID, Channel, the EventData values at the top level, Message), posted to
   the API with an ingest key, and acknowledged only once the API has them; the
   batch's bookmark is then saved. An unacknowledged batch is sent again.

Messages are SOAP 1.2 in UTF-8 or UTF-16 (WinRM's default); answers use the
request's encoding. XML with a DOCTYPE or entity declaration is refused (no
entity expansion). Kerberos (HTTP on 5985) is not supported: HTTPS with client
certificates only.

    LOGFORGE_API_URL, LOGFORGE_INGEST_KEY         where events go (logs:write)
    LOGFORGE_WEF_PUBLIC_URL=https://wec.acme.local:5986   the address hosts reach
    LOGFORGE_WEF_CERT / LOGFORGE_WEF_KEY           the server certificate
    LOGFORGE_WEF_CA                                CA (bundle) that issued the hosts' certificates
    LOGFORGE_WEF_QUERY                             a QueryList (default: Security, System, Sysmon)
    LOGFORGE_WEF_STATE=/var/lib/logforge-wef/bookmarks.json
    LOGFORGE_WEF_PORT=5986, LOGFORGE_WEF_MAX_TIME=30, LOGFORGE_WEF_HEARTBEAT=3600
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

logger = logging.getLogger("wef_receiver")

NS = {
    "s": "http://www.w3.org/2003/05/soap-envelope",
    "a": "http://schemas.xmlsoap.org/ws/2004/08/addressing",
    "e": "http://schemas.xmlsoap.org/ws/2004/08/eventing",
    "n": "http://schemas.xmlsoap.org/ws/2004/09/enumeration",
    "w": "http://schemas.dmtf.org/wbem/wsman/1/wsman.xsd",
    "p": "http://schemas.microsoft.com/wbem/wsman/1/wsman.xsd",
    "m": "http://schemas.microsoft.com/wbem/wsman/1/subscription",
    "c": "http://schemas.xmlsoap.org/ws/2002/12/policy",
    "auth": "http://schemas.microsoft.com/wbem/wsman/1/authentication",
    "ev": "http://schemas.microsoft.com/win/2004/08/events/event",
}
ACTION = {
    "enumerate": "http://schemas.xmlsoap.org/ws/2004/09/enumeration/Enumerate",
    "enumerate_response": "http://schemas.xmlsoap.org/ws/2004/09/enumeration/EnumerateResponse",
    "subscribe": "http://schemas.xmlsoap.org/ws/2004/08/eventing/Subscribe",
    "events": "http://schemas.dmtf.org/wbem/wsman/1/wsman/Events",
    "heartbeat": "http://schemas.dmtf.org/wbem/wsman/1/wsman/Heartbeat",
    "ack": "http://schemas.dmtf.org/wbem/wsman/1/wsman/Ack",
    "end": "http://schemas.xmlsoap.org/ws/2004/08/eventing/SubscriptionEnd",
}
EVENT_DELIVERY = "http://schemas.dmtf.org/wbem/wsman/1/wsman/Events"
EVENTLOG_URI = "http://schemas.microsoft.com/wbem/wsman/1/windows/EventLog"
DEFAULT_QUERY = ('<QueryList><Query Id="0">'
                 '<Select Path="Security">*</Select>'
                 '<Select Path="System">*[System[(Level&lt;=3)]]</Select>'
                 '<Select Path="Microsoft-Windows-Sysmon/Operational">*</Select>'
                 '<Select Path="Microsoft-Windows-PowerShell/Operational">*[System[(EventID=4104)]]</Select>'
                 '</Query></QueryList>')
MAX_BODY = 16 * 1024 * 1024
_UNSAFE = re.compile(r"<!\s*(DOCTYPE|ENTITY)", re.I)


class WefError(ValueError):
    """A request this receiver can't take (bad XML, unknown action)."""


# -- encoding ------------------------------------------------------------------------

def decode(body: bytes, content_type: str = "") -> Tuple[str, str]:
    """(text, charset) of a SOAP body: UTF-16 (with or without a BOM) or UTF-8."""
    charset = "utf-8"
    m = re.search(r"charset=([\w-]+)", content_type or "", re.I)
    if body[:2] in (b"\xff\xfe", b"\xfe\xff"):
        charset = "utf-16"
    elif m:
        charset = m.group(1).lower()
    elif len(body) > 1 and body[1:2] == b"\x00":
        charset = "utf-16-le"
    text = body.decode("utf-16" if charset.startswith("utf-16") else charset, errors="replace")
    return text.lstrip("\ufeff"), ("utf-16" if charset.startswith("utf-16") else "utf-8")


def encode(text: str, charset: str) -> Tuple[bytes, str]:
    if charset == "utf-16":
        return b"\xff\xfe" + text.encode("utf-16-le"), "application/soap+xml;charset=UTF-16"
    return text.encode("utf-8"), "application/soap+xml;charset=UTF-8"


def parse_xml(text: str) -> ET.Element:
    if _UNSAFE.search(text):
        raise WefError("XML with a DOCTYPE or entity declaration is refused")
    try:
        return ET.fromstring(text)
    except ET.ParseError as e:
        raise WefError(f"not XML: {e}") from None


def _text(el: Optional[ET.Element], path: str) -> str:
    found = el.find(path, NS) if el is not None else None
    return (found.text or "").strip() if found is not None and found.text else ""


# -- event XML to the windows pack's JSON ----------------------------------------------

def event_to_record(xml: str) -> Dict[str, Any]:
    """One rendered event (<Event xmlns=".../event">) as NXLog-style JSON."""
    root = parse_xml(xml)
    system = root.find("ev:System", NS)
    if system is None:
        raise WefError("event without a System element")
    provider = system.find("ev:Provider", NS)
    created = system.find("ev:TimeCreated", NS)
    record: Dict[str, Any] = {
        "EventTime": _iso(created.get("SystemTime")) if created is not None else None,
        "Hostname": _text(system, "ev:Computer"),
        "EventID": int(_text(system, "ev:EventID") or 0),
        "Channel": _text(system, "ev:Channel"),
        "ProviderName": provider.get("Name") if provider is not None else None,
        "RecordNumber": int(_text(system, "ev:EventRecordID") or 0),
        "Keywords": _text(system, "ev:Keywords"),
        "Level": int(_text(system, "ev:Level") or 0),
    }
    execution = system.find("ev:Execution", NS)
    if execution is not None:
        record["ProcessID"] = int(execution.get("ProcessID") or 0)
    security = system.find("ev:Security", NS)
    if security is not None and security.get("UserID"):
        record["UserID"] = security.get("UserID")
    data = root.find("ev:EventData", NS)
    if data is not None:
        unnamed = []
        for item in data.findall("ev:Data", NS):
            name, value = item.get("Name"), (item.text or "")
            if name:
                record.setdefault(name, value)
            elif value:
                unnamed.append(value)
        if unnamed:
            record["Data"] = unnamed
    user_data = root.find("ev:UserData", NS)
    if user_data is not None:  # e.g. 1102 log cleared: <UserData><LogFileCleared><SubjectUserName>...
        for child in list(user_data):
            for field in list(child):
                record.setdefault(field.tag.split("}")[-1], field.text or "")
    message = root.find("ev:RenderingInfo/ev:Message", NS)
    if message is not None and message.text:
        record["Message"] = message.text
    return {k: v for k, v in record.items() if v not in (None, "")}


def _iso(value: Optional[str]) -> Optional[str]:
    """SystemTime has 7 fractional digits; keep 6."""
    if not value:
        return None
    m = re.match(r"^(.*T\d\d:\d\d:\d\d)(?:\.(\d+))?(Z|[+-]\d\d:\d\d)?$", value)
    if not m:
        return value
    frac = (m.group(2) or "")[:6]
    return m.group(1) + (f".{frac}" if frac else "") + (m.group(3) or "Z")


# -- the collector -------------------------------------------------------------------

class Bookmarks:
    """Each host's last acknowledged bookmark, kept in a JSON file."""

    def __init__(self, path: Optional[str]):
        self.path = Path(path) if path else None
        self.lock = threading.Lock()
        self.data: Dict[str, str] = {}
        if self.path and self.path.is_file():
            try:
                self.data = json.loads(self.path.read_text())
            except ValueError:
                logger.warning("bookmarks file %s unreadable, starting empty", self.path)

    def get(self, machine: str) -> Optional[str]:
        return self.data.get(machine.lower())

    def set(self, machine: str, bookmark: str) -> None:
        with self.lock:
            self.data[machine.lower()] = bookmark
            if self.path:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self.path.with_suffix(".tmp")
                tmp.write_text(json.dumps(self.data))
                tmp.replace(self.path)


class Collector:
    def __init__(self, public_url: str, client, issuer_thumbprint: str = "", query: str = DEFAULT_QUERY,
                 bookmarks: Optional[Bookmarks] = None, subscription_id: Optional[str] = None,
                 max_time: int = 30, heartbeat: int = 3600):
        self.public_url = public_url.rstrip("/")
        self.client = client  # ingest_client.IngestClient: async post(batch) -> bool
        self.thumbprint = issuer_thumbprint.replace(":", "").replace(" ", "").upper()
        self.query = query
        self.bookmarks = bookmarks or Bookmarks(None)
        self.subscription_id = (subscription_id or str(uuid.uuid5(uuid.NAMESPACE_URL, self.public_url))).upper()
        self.version = str(uuid.uuid5(uuid.NAMESPACE_OID, self.query + self.subscription_id)).upper()
        self.max_time, self.heartbeat = max_time, heartbeat
        self.stats = {"enumerations": 0, "batches": 0, "events": 0, "heartbeats": 0, "failed_posts": 0,
                      "bad_events": 0}

    # Envelope helpers
    @staticmethod
    def _header(action: str, relates_to: str, to: str = "") -> str:
        return (f'<s:Header><a:Action s:mustUnderstand="true">{action}</a:Action>'
                f'<a:MessageID>uuid:{str(uuid.uuid4()).upper()}</a:MessageID>'
                f'<a:RelatesTo>{_escape(relates_to)}</a:RelatesTo>'
                + (f'<a:To>{_escape(to)}</a:To>' if to else "") + '</s:Header>')

    @staticmethod
    def _envelope(header: str, body: str) -> str:
        ns = " ".join(f'xmlns:{k}="{v}"' for k, v in NS.items() if k in ("s", "a", "e", "n", "w", "p", "m"))
        return f'<s:Envelope {ns}>{header}<s:Body>{body}</s:Body></s:Envelope>'

    def subscribe_message(self, machine: str) -> str:
        notify = f"{self.public_url}/wsman/subscriptions/{self.subscription_id}"
        policy = ""
        if self.thumbprint:
            policy = (f'<c:Policy xmlns:c="{NS["c"]}" xmlns:auth="{NS["auth"]}"><c:ExactlyOne><c:All>'
                      '<auth:Authentication Profile="http://schemas.dmtf.org/wbem/wsman/1/wsman/secprofile/https/mutual">'
                      f'<auth:ClientCertificate><auth:Thumbprint Role="issuer">{self.thumbprint}</auth:Thumbprint>'
                      '</auth:ClientCertificate></auth:Authentication></c:All></c:ExactlyOne></c:Policy>')
        bookmark = self.bookmarks.get(machine)
        header = ('<s:Header>'
                  f'<a:Action s:mustUnderstand="true">{ACTION["subscribe"]}</a:Action>'
                  '<w:MaxEnvelopeSize s:mustUnderstand="true">512000</w:MaxEnvelopeSize>'
                  f'<a:MessageID>uuid:{str(uuid.uuid4()).upper()}</a:MessageID>'
                  '<w:Locale xml:lang="en-US" s:mustUnderstand="false"/>'
                  '<p:DataLocale xml:lang="en-US" s:mustUnderstand="false"/>'
                  '<w:OptionSet s:mustUnderstand="true" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
                  '<w:Option Name="CDATA" xsi:nil="true"/><w:Option Name="IgnoreChannelError" xsi:nil="true"/>'
                  + ('' if bookmark else '<w:Option Name="ReadExistingEvents" xsi:nil="true"/>') +
                  '</w:OptionSet>'
                  '<w:OperationTimeout>PT60.000S</w:OperationTimeout>'
                  '<a:ReplyTo><a:Address s:mustUnderstand="true">'
                  'http://schemas.xmlsoap.org/ws/2004/08/addressing/role/anonymous</a:Address></a:ReplyTo>'
                  f'<w:ResourceURI s:mustUnderstand="true">{EVENTLOG_URI}</w:ResourceURI>'
                  '</s:Header>')
        body = ('<e:Subscribe>'
                f'<e:Delivery Mode="{EVENT_DELIVERY}">'
                f'<w:Heartbeats>PT{self.heartbeat}.000S</w:Heartbeats>'
                f'<e:NotifyTo><a:Address>{_escape(notify)}</a:Address>{policy}</e:NotifyTo>'
                '<w:ConnectionRetry Total="5">PT60.0S</w:ConnectionRetry>'
                f'<w:MaxTime>PT{self.max_time}.000S</w:MaxTime>'
                '<w:MaxEnvelopeSize Policy="Notify">512000</w:MaxEnvelopeSize>'
                '<w:Locale xml:lang="en-US" s:mustUnderstand="false"/>'
                '<w:ContentEncoding>UTF-16</w:ContentEncoding>'
                '</e:Delivery>'
                '<w:Filter Dialect="http://schemas.microsoft.com/win/2004/08/events/eventquery">'
                f'{self.query}</w:Filter>'
                + (f'<w:Bookmark>{bookmark}</w:Bookmark>' if bookmark else '') +
                '<w:SendBookmarks/>'
                '</e:Subscribe>')
        return self._envelope(header, body)

    def enumerate_response(self, request: ET.Element, machine: str) -> str:
        self.stats["enumerations"] += 1
        message_id = _text(request, "s:Header/a:MessageID")
        item = (f'<m:Subscription><m:Version>uuid:{self.version}</m:Version>'
                f'{self.subscribe_message(machine)}</m:Subscription>')
        body = (f'<n:EnumerateResponse><n:EnumerationContext></n:EnumerationContext>'
                f'<w:Items>{item}</w:Items><w:EndOfSequence/></n:EnumerateResponse>')
        return self._envelope(self._header(ACTION["enumerate_response"], message_id), body)

    def ack(self, request: ET.Element) -> str:
        return self._envelope(self._header(ACTION["ack"], _text(request, "s:Header/a:MessageID"),
                                           _text(request, "s:Header/a:To")), "")

    async def events(self, request: ET.Element) -> Tuple[bool, int]:
        """Convert, post, then save the bookmark. (accepted, events)."""
        machine = _machine(request)
        records = []
        for ev in request.findall("s:Body/w:Events/w:Event", NS):
            xml = (ev.text or "").strip() or "".join(ET.tostring(c, encoding="unicode") for c in list(ev))
            try:
                record = event_to_record(xml)
            except (WefError, ValueError) as e:
                self.stats["bad_events"] += 1
                logger.warning("unreadable event from %s: %s", machine, e)
                continue
            records.append({"ts": record.get("EventTime") or datetime.now(timezone.utc).isoformat(),
                            "service": "windows", "host": record.get("Hostname") or machine, "level": "info",
                            "msg": json.dumps(record, separators=(",", ":")),
                            "attrs": {"wef_machine": machine, "wef_subscription": self.subscription_id}})
        if records and not await self.client.post(records):
            self.stats["failed_posts"] += 1
            return False, 0
        bookmark_el = request.find("s:Header/w:Bookmark", NS)
        if bookmark_el is not None and machine:
            inner = "".join(ET.tostring(c, encoding="unicode") for c in list(bookmark_el))
            if inner:
                self.bookmarks.set(machine, _strip_ns(inner))
        self.stats["batches"] += 1
        self.stats["events"] += len(records)
        return True, len(records)

    async def handle(self, path: str, body: bytes, content_type: str) -> Tuple[int, bytes, str]:
        """(status, body, content type) for one POST."""
        if len(body) > MAX_BODY:
            return 413, b"", "text/plain"
        text, charset = decode(body, content_type)
        try:
            request = parse_xml(text)
        except WefError as e:
            return 400, str(e).encode(), "text/plain"
        action = _text(request, "s:Header/a:Action")
        if path.rstrip("/").lower().endswith("/wsman/subscriptionmanager/wec") and action == ACTION["enumerate"]:
            return (200, *encode(self.enumerate_response(request, _machine(request)), charset))
        if path.lower().startswith("/wsman/subscriptions/"):
            if action == ACTION["events"]:
                ok, _ = await self.events(request)
                if not ok:  # not acknowledged: the host sends the batch again
                    return 503, b"", "text/plain"
                return (200, *encode(self.ack(request), charset))
            if action == ACTION["heartbeat"]:
                self.stats["heartbeats"] += 1
                return (200, *encode(self.ack(request), charset))
            if action == ACTION["end"]:
                return 200, b"", "text/plain"
        return 400, f"unexpected action {action!r} at {path}".encode(), "text/plain"


def _machine(request: ET.Element) -> str:
    """The sending host: MachineID in the header (WinRM sets it), else the addressing From."""
    for path in ("s:Header/p:MachineID", "s:Header/w:MachineID", "s:Header/a:From/a:Address"):
        value = _text(request, path)
        if value:
            return value
    return ""


def _escape(text: str) -> str:
    return (text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _strip_ns(xml: str) -> str:
    """ElementTree writes ns0: prefixes for a default namespace; the bookmark goes back without them."""
    return re.sub(r'\s?xmlns:ns\d+="[^"]*"', "", re.sub(r"<(/?)ns\d+:", r"<\1", xml))


def ca_thumbprint(path: str) -> str:
    """SHA-1 thumbprint (as Windows shows it) of the first certificate in a PEM file."""
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization

    cert = x509.load_pem_x509_certificate(Path(path).read_bytes())
    return hashlib.sha1(cert.public_bytes(serialization.Encoding.DER)).hexdigest().upper()  # noqa: S324


# -- the server ----------------------------------------------------------------------

def make_app(collector: Collector):
    from starlette.applications import Starlette
    from starlette.requests import Request
    from starlette.responses import JSONResponse, Response
    from starlette.routing import Route

    async def wsman(request: Request) -> Response:
        body = await request.body()
        status, payload, content_type = await collector.handle(request.url.path, body,
                                                               request.headers.get("content-type", ""))
        return Response(payload, status_code=status, media_type=content_type)

    async def stats(request: Request) -> Response:
        return JSONResponse(collector.stats)

    return Starlette(routes=[Route("/wsman/{rest:path}", wsman, methods=["POST"]),
                             Route("/stats", stats, methods=["GET"])])


def main() -> None:
    import ssl

    import uvicorn

    from ingest_client import IngestClient, require_key

    logging.basicConfig(level=logging.INFO)
    key = require_key(os.getenv("LOGFORGE_INGEST_KEY", ""))
    public_url = os.environ["LOGFORGE_WEF_PUBLIC_URL"]
    ca = os.environ["LOGFORGE_WEF_CA"]
    collector = Collector(
        public_url, IngestClient(os.getenv("LOGFORGE_API_URL", "http://api:8080"), key, name="wef"),
        issuer_thumbprint=os.getenv("LOGFORGE_WEF_ISSUER_THUMBPRINT") or ca_thumbprint(ca),
        query=os.getenv("LOGFORGE_WEF_QUERY") or DEFAULT_QUERY,
        bookmarks=Bookmarks(os.getenv("LOGFORGE_WEF_STATE", "/var/lib/logforge-wef/bookmarks.json")),
        subscription_id=os.getenv("LOGFORGE_WEF_SUBSCRIPTION_ID") or None,
        max_time=int(os.getenv("LOGFORGE_WEF_MAX_TIME", "30")), heartbeat=int(os.getenv("LOGFORGE_WEF_HEARTBEAT", "3600")))
    logger.info("WEF collector on %s, subscription %s, CA thumbprint %s", public_url, collector.subscription_id,
                collector.thumbprint)
    uvicorn.run(make_app(collector), host=os.getenv("LOGFORGE_WEF_LISTEN", "0.0.0.0"),
                port=int(os.getenv("LOGFORGE_WEF_PORT", "5986")),
                ssl_certfile=os.environ["LOGFORGE_WEF_CERT"], ssl_keyfile=os.environ["LOGFORGE_WEF_KEY"],
                ssl_ca_certs=ca, ssl_cert_reqs=ssl.CERT_REQUIRED, log_level="info")


if __name__ == "__main__":
    main()
