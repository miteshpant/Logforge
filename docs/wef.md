# Windows Event Forwarding

The WEF collector (`apps/api/wef_receiver.py`) receives Windows event logs
the way a Windows Event Collector does, through **source-initiated
subscriptions**. Windows hosts need no agent. Group Policy points them at the
collector, and they send their Security, System, Sysmon and PowerShell logs
over HTTPS with a machine certificate.

## How it works

1. Each host asks the collector for its subscriptions
   (`POST /wsman/SubscriptionManager/WEC`, WS-Enumeration). The answer is one
   subscription with:
   - the event query;
   - where to deliver (`/wsman/subscriptions/<id>`);
   - how often: a batch at least every 30 s, a heartbeat every hour;
   - the issuer CA's thumbprint, which tells the host to authenticate with a
     certificate from that CA;
   - the host's last bookmark, if it has sent before.

   A new host first sends its existing events (`ReadExistingEvents`). A
   known host resumes from its bookmark.
2. The host posts batches of events and heartbeats to that address. Each
   event's XML becomes the JSON the [windows pack](packs.md) reads, with
   NXLog's field names: `EventTime`, `Hostname`, `EventID`, `Channel`,
   `ProviderName`, every `EventData` value at the top level (and
   `UserData`'s, for events such as 1102), and `Message`. The pack's
   pipeline, OCSF mapping and rules apply as they do to NXLog and
   Winlogbeat.
3. A batch is acknowledged only once the API has accepted it. The batch's
   bookmark is then saved, so the delivery is at least once. If the API
   refuses a batch, the host gets a 503 and sends it again.

Messages are SOAP over HTTPS, in UTF-16 (WinRM's default) or UTF-8. Answers
use the request's encoding. XML with a DOCTYPE or entity declaration is
refused. Only certificate authentication over HTTPS is supported; Kerberos
over HTTP (port 5985) is not.

## Setting it up

1. **Certificates.** The collector needs a server certificate whose name the
   hosts use (`wec.acme.local`). It also needs the CA that issues the hosts'
   machine certificates, usually your AD CS "Computer" template with client
   authentication. Hosts must trust the CA that signed the server
   certificate.
2. **Run the collector.**
   - Docker: `docker compose --profile wef up -d wef`, with
     `LOGFORGE_INGEST_KEY` (a key with `logs:write`) and
     `LOGFORGE_WEF_PUBLIC_URL=https://wec.acme.local:5986`. Put
     `server.pem`, `server.key` and `ca.pem` in `infra/docker/wef/`.
   - Kubernetes: set `wef.enabled`, `wef.publicUrl`, `wef.tlsSecret` and
     `wef.caSecret`, and create `logforge-wef` with the ingest key. Bookmarks
     are kept on a volume (`wef.persistence`). Without one, a restart makes
     every host resend its existing events.
3. **Group Policy**, on the hosts' OU:
   - Computer Configuration → Administrative Templates → Windows Components →
     Event Forwarding → *Configure target Subscription Manager*:
     `Server=https://wec.acme.local:5986/wsman/SubscriptionManager/WEC,Refresh=60,IssuerCA=<CA thumbprint>`.
     The collector logs the thumbprint it uses when it starts.
   - Give `NETWORK SERVICE` read access to the Security log, by adding
     it to *Event Log Readers* or through the channel's ACL.
   - WinRM must be running on the hosts (`winrm quickconfig`).

| Variable | Default | |
|---|---|---|
| `LOGFORGE_WEF_PUBLIC_URL` | (required) | the address hosts reach, as in the server certificate |
| `LOGFORGE_WEF_CERT`, `LOGFORGE_WEF_KEY` | (required) | the server certificate and key |
| `LOGFORGE_WEF_CA` | (required) | the CA (bundle) that issued the hosts' certificates; only they can connect |
| `LOGFORGE_WEF_ISSUER_THUMBPRINT` | from `LOGFORGE_WEF_CA` | the thumbprint advertised to the hosts |
| `LOGFORGE_WEF_QUERY` | Security; System warnings and errors; Sysmon; PowerShell 4104 | a `QueryList` |
| `LOGFORGE_WEF_STATE` | `/var/lib/logforge-wef/bookmarks.json` | the hosts' bookmarks |
| `LOGFORGE_WEF_MAX_TIME`, `LOGFORGE_WEF_HEARTBEAT` | 30, 3600 | seconds between batches and between heartbeats |
| `LOGFORGE_WEF_PORT` | 5986 | |

`GET /stats` (also over TLS with a client certificate) counts enumerations,
batches, events, heartbeats, refused posts and unreadable events.

## Tested

`tests/test_wef_receiver.py`:

- Event XML (Security 4625, Sysmon 1, a 1102 with `UserData`) converts to
  the windows pack's JSON. The pack then maps it to OCSF and fires its
  rules: Office starting a shell, encoded PowerShell, log cleared.
- Enumeration answers a subscription with the delivery address, the issuer
  thumbprint, the query and no bookmark. After a batch, the next answer
  carries the host's bookmark and no longer asks for existing events.
- Events are posted to the API and then acknowledged. A refused post is
  neither acknowledged nor bookmarked.
- UTF-16 and UTF-8 bodies; heartbeats; unreadable events are skipped and
  counted; entity declarations are refused.
- Over real TLS with client certificates, a host with a certificate from
  the CA enumerates and delivers. A client without a certificate, or with
  one from another CA, fails the handshake.

**Not yet tested against Windows.** The messages in the tests follow the
WS-Management specification (MS-WSMV) and WinRM's documented behaviour.
They were not captured from a Windows host, and no Windows machine was
available to run this against.
