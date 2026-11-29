# Threat intelligence and enrichment

Logforge checks every ingested event against your threat-intelligence
indicators, stamps what matches onto the event, raises alerts for known-bad
activity, and searches recent logs again whenever new indicators arrive. The
same ingest step can also add GeoIP/ASN, reverse DNS and asset or user context.

![Threat Intelligence page](images/threat-intel.png)

## Feeds

Open **Security → Threat Intel → Feeds** to add a built-in feed or your own.
Each feed has a URL, a format, a fetch interval, a confidence (0–100) and a
TTL. An indicator expires TTL days after the feed last listed it.

| Built-in feed | Format | Account |
|---|---|---|
| abuse.ch Feodo Tracker (botnet C2 IPs) | `feodo_json` | none |
| abuse.ch URLhaus (malware URLs) | `urlhaus` | `ABUSECH_AUTH_KEY` |
| abuse.ch ThreatFox (IOCs) | `threatfox` | `ABUSECH_AUTH_KEY` |
| AlienVault OTX (subscribed pulses) | `otx` | `OTX_API_KEY` |
| MISP (your server) | `misp_sync` | `MISP_API_KEY` |
| OpenCTI (your platform) | `opencti` | `OPENCTI_TOKEN` |
| TAXII 2.1 collection (a commercial feed, or MISP or OpenCTI's own TAXII) | `taxii` | `TAXII_BASIC_AUTH` |

The last three read your server, so creating one from its template needs the
server's `url`.

Custom feeds can use any of these formats:

- `plain`: one indicator per line; `#` starts a comment.
- `csv`: options `value_column`, `type_column` (or a fixed `type`) and `threat_type`.
- `misp`: MISP attribute export.
- `stix`: a STIX 2.1 bundle.
- `urlhaus`, `threatfox`, `otx`, `feodo_json`.

Feeds must use HTTPS.

### TAXII, OpenCTI and MISP

These three are read incrementally: each run asks only for what is new
since the last run. The run's cursor is kept in the feed's options
(`options.cursor`) and saved with the run.

- **`taxii`**: the objects endpoint of a TAXII 2.1 collection
  (`https://server/api-root/collections/<id>/objects/`). Pages are read
  with `limit` and `next` for as long as the server says `more`. Only
  indicators are asked for, and the cursor is `added_after`.
- **`opencti`**: the platform's GraphQL API (`https://host/graphql`). It
  reads STIX indicators updated since the cursor, oldest first, 500 at a
  time, keeping OpenCTI's score as the confidence, its labels as tags, and
  `valid_until` as the expiry.
- **`misp_sync`**: `/attributes/restSearch`. It reads IDS attributes
  changed since the cursor, page by page, with event tags merged into each
  attribute's tags. Attributes on MISP warning lists are skipped.

A run reads at most 50 pages. If a source has more, the cursor stays where
it was, and the next run carries on from there. Each cursor starts 5
minutes early, so nothing added during a run is missed; repeats are
merged.

Some servers want a scheme before the key: OpenCTI wants
`Authorization: Bearer <token>`, and TAXII servers often want
`Basic <base64 user:password>`. Set the scheme as `options.auth_prefix`
(`"Bearer "`, `"Basic "`); the templates already do.

**API keys are never stored in Logforge.** A feed names an environment
variable (`secret_env`), and its value is sent in the header the feed names
(`auth_header`, e.g. `Auth-Key`). The UI and API only report whether that
variable is set. abuse.ch keys are free: sign in at https://auth.abuse.ch/.

The scheduler checks every minute and fetches the feeds that are due. Set
`THREAT_FEEDS_SCHEDULER=off` to disable it, for example on API replicas
other than one. **Run now** fetches a feed immediately.

Before indicators are stored:

- they are normalised: defanged values such as `hxxp://evil[.]example` are
  restored, and case and trailing dots are normalised;
- they are deduplicated;
- internal addresses are dropped: RFC 1918, loopback, link-local, CGNAT and
  multicast. A feed that lists `10.0.0.5` cannot raise alerts for your own
  network.

## Community intel

Tenants that opt in share the indicators their analysts added by hand
(feed indicators are already public). In return they receive what at least
**three different members** shared in the last 90 days, as the built-in feed
**Logforge community**. Each run of the feed first shares the tenant's
indicators and then reads the published ones.

| Shared | Never shared |
|---|---|
| The indicator's type and value, and its threat type as one short lower-case word (`phishing`, `command_and_control`; anything else becomes `malicious`) | Your tenant id. A contributor is HMAC-SHA256 of the tenant under `LOGFORGE_COMMUNITY_KEY`, so contributions can be counted and withdrawn but not traced. |
| | Who added it, tags, descriptions, confidence |
| | Email indicators (they name people), indicators below confidence 50, and indicators from feeds |

- **The three-member threshold:** no tenant's mistake or private knowledge
  is published alone.
- **Confidence:** a published indicator's confidence is 40 plus 15 per
  contributor, at most 90. Its tag (`community:3`) says how many members
  shared it.
- **Opting out:** an indicator you delete is withdrawn on the feed's next
  run. Opting out withdraws everything at once and stops the feed.

`GET /v1/security/intel/community` shows the tenant's status and the number
of published indicators. `PUT` with `{"opted_in": true}` opts in, and needs
`settings:write`, as sharing with other tenants is an admin's decision.
Without `LOGFORGE_COMMUNITY_KEY` (at least 16 characters, the same on every
API replica), community intel is off. In a hosted deployment the key is the
operator's.

## Your own indicators

Add an IP, domain, URL, hash or email on the **Indicators** tab, or with
`POST /v1/security/intel/indicators`:

```json
{"value": "login-acme-sso[.]example", "threat_type": "phishing", "confidence": 80, "tags": ["campaign-7"]}
```

The search box matches value, source and tag. Each indicator shows
**Seen (7d)**, the number of your logs from the last 7 days that mention it.

## Matching at ingest

Each batch is checked against the tenant's active indicators, which are
held in one of two places:

- **In memory** (`THREAT_INTEL_MATCHING=memory`, the default). Every API
  and ingest worker process holds the indicators, reloaded every 60 s or
  when indicators change through the API. About 12 µs per event.
- **A ClickHouse dictionary** (`THREAT_INTEL_MATCHING=dictionary`, set in
  the compose stack). The indicators are held once, in ClickHouse, as
  `threat_indicators_dict`, keyed on (tenant, type, value) and reloaded
  from the table every 30 to 60 s. API changes reload it at once. Each
  batch's candidates go to it in a single query: every IP, domain and
  parent domain, URL and URL host, hash and email.
  - **Measured locally:** 1,000,000 indicators took 675 MB in ClickHouse,
    held once instead of per process. A batch of 500 events took 62 ms
    (0.12 ms per event).
  - **Trade-off:** it is slower per event than in memory, and its memory
    does not grow with the number of workers.
  - **Pipelines:** a pipeline's `threat_intel` processor asks for one value
    at a time, cached within the batch.
  - **Setup:** the dictionary reads the table through the named collection
    `logforge_local` (`infra/docker/clickhouse/config.d/local_source.xml`),
    which takes the credentials from the ClickHouse container's
    environment. With Helm or your own ClickHouse, add that file to the
    server's `config.d` before setting the variable.

These fields are checked, both at the top level and in `attrs`:

| Type | Fields |
|---|---|
| IP | `src_ip`, `dst_ip`, `dest_ip`, `remote_addr`, `client_ip`, `server_ip`, `ip` |
| Domain | `domain`, `query`, `dns_query`, `server_name`, `sni`, `dest_domain`, and the host of every URL field |
| URL | `url`, `http_uri`, `request_url`, `referrer` |
| Hash | `md5`, `sha1`, `sha256`, `hash`, `file_hash` |
| Email | `email`, `sender`, `recipient`, `from_address` |

A domain indicator also matches its subdomains: `c2.badactor.example`
matches `api.c2.badactor.example`, but not `badactor.example`.

A match is stamped on the event:

```json
"attrs": {"threat": {"matched": true, "max_confidence": 90, "threat_types": ["botnet_cc"],
  "indicators": [{"field": "dst_ip", "value": "50.16.16.211", "type": "ip", "threat_type": "botnet_cc",
                  "confidence": 90, "source": "abuse.ch Feodo Tracker", "tags": ["QakBot"]}]}}
```

Two shipped rules alert on stamped events, and any rule can use
`threat.*` fields:

- `lf-ti-known-c2` (T1071, high): `threat_types` contains `botnet_cc`;
- `lf-ti-malware-delivery` (T1105): a malware-download URL.

Intel alerts go through case grouping like any other alert. Case pages and
the Events list show an intel badge, for example "Known botnet C2 ·
abuse.ch Feodo Tracker · 90%".

## Retro-hunting

When a feed run or a manual add brings in new indicators, Logforge searches
the tenant's logs from the last 7 days for them. The search covers the same
fields as ingest matching, including subdomains and URL hosts. Each past
match is raised as `lf-ti-retro-match`, stamped with `"retro": true`, and
routed into a case. A run raises at most 1,000 alerts.

## Enrichment processors

These are configured with files you download or export yourself and mount
into the API container:

| Variable | Contents |
|---|---|
| `GEOIP_CITY_CSV` | DB-IP Lite city or country CSV (https://db-ip.com/db/lite.php, CC BY 4.0) |
| `GEOIP_ASN_CSV` | DB-IP Lite ASN CSV |
| `ASSETS_CSV` | Your assets, keyed by a `host` column; other columns become attributes |
| `USERS_CSV` | Your users, keyed by a `user` column |
| `REVERSE_DNS=on` | Reverse DNS for external addresses, cached. Off by default because a lookup can hold up ingest for up to 0.5 s |

The results are written to `attrs.geo` (per IP field: country, city, ASN,
AS organisation), `attrs.rdns`, `attrs.asset` and `attrs.identity`.
Internal addresses get no GeoIP lookup.

## Cost

Matching against 100,000 indicators adds about 12 µs per event, about 2% of
what an event costs end to end on the reference stack (see
[Benchmarks](benchmarks/README.md)).

## Limits

- Fetching needs outbound HTTPS from the API container to the feed hosts.
  In the reference compose setup the containers have no outbound DNS, so
  **Run now** records a `ConnectError`. Allow egress, or run the scheduler
  where it has network access.
- URLhaus and ThreatFox anonymous downloads now return `410 Gone`. Their
  APIs need an Auth-Key, so those two parsers are tested against fixtures in
  the documented API format. Only Feodo was fetched live.
- GeoIP has been tested against DB-IP-format fixtures, not the full
  download.
- In memory, every process holds every indicator; with tens of millions,
  use the dictionary (and size ClickHouse at about 0.7 KB per indicator).
- TAXII, OpenCTI and MISP paging is tested against fake servers written
  from the TAXII 2.1 specification, OpenCTI's GraphQL schema and MISP's
  restSearch API. It has not yet been run against live instances.
