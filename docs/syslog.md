# Syslog

Firewalls, switches, appliances and most Unix systems send syslog. The
**syslog receiver** (`python -m syslog_receiver`) listens for it and posts it
to the API in batches, with an **ingest key**, so it's stored, parsed,
detected on and metered like everything else.

## Run it

Create an ingest key: Settings → API keys → a key with `logs:write`.

**Compose** (UDP and TCP 5514):

```bash
LOGFORGE_INGEST_KEY=lf_... docker compose -f infra/docker/compose.yml --profile syslog up -d syslog
```

**Helm**:

```bash
kubectl create secret generic logforge-syslog --from-literal=ingest-key=lf_...
```

```bash
helm upgrade logforge deploy/helm/logforge --reuse-values --set syslog.enabled=true
```

The chart gives it a `LoadBalancer` Service on UDP and TCP 5514
(`syslog.service.type`). For TLS, put a certificate in a `kubernetes.io/tls`
Secret and set `syslog.tls=6514` and `syslog.tlsSecret`.

| Setting | Default | |
|---|---|---|
| `LOGFORGE_API_URL` | `http://api:8080` | where batches go |
| `LOGFORGE_INGEST_KEY` | (required) | an API key with `logs:write`; it decides the tenant |
| `LOGFORGE_SYSLOG_UDP`, `_TCP`, `_TLS` | 5514, 5514, off | ports; empty or 0 turns one off |
| `LOGFORGE_SYSLOG_TLS_CERT`, `_TLS_KEY` | | PEM files for TLS |
| `LOGFORGE_SYSLOG_PIPELINE` | | an [ingest pipeline](pipelines.md) for these logs, e.g. one that parses CEF or LEEF, or `panos` for Palo Alto Networks firewalls (PAN-OS's header has no program tag to route on), or `zscaler-nss-web` for a Zscaler NSS feed: run a receiver per source with this set |
| `LOGFORGE_SYSLOG_QUEUE` | 100000 | messages held while the API can't take them |
| `LOGFORGE_SYSLOG_HEALTH` | 8514 | `GET /` returns received, sent, dropped and queued counts |

## What it understands

- **RFC 5424** and **RFC 3164** (BSD) messages. RFC 5424 structured data
  is kept as `attrs.sd` (`{"id@pen": {"param": "value"}}`); escaped
  quotes, brackets and spaces in values are handled. RFC 3164 has no year:
  a date ahead of now is taken as last year's.
- **TCP framing**: octet counting (`LEN SP MSG`, RFC 6587) and a newline
  after each message, mixed on one connection. A message is cut at 64 KiB.
- Each event records the sender's address (`attrs.syslog_peer`), also its
  host when the message has none.

## Delivery

Batches of up to 500 messages, at least every second. If the API refuses or
can't be reached, the batch is retried (1 s, doubling to 30 s):

- **TCP and TLS** senders are slowed while the queue is full (the receiver
  stops reading), so nothing they sent is dropped.
- **UDP** has no way to slow a sender: when the queue is full the oldest UDP
  messages are dropped, and counted (`dropped` on the health port). Use TCP
  where losing messages matters.

Measured on the compose stack: 20 UDP and 30 TCP messages from a local
sender were all stored and searchable by host within seconds (50 received,
50 sent, 0 dropped).
